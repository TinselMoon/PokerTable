#!/usr/bin/env python3
"""Teste isolado de PCB (IR + 2 LEDs) e Câmera CSI com preview ao vivo no navegador.

Uso (dentro de ~/PokerTable/servidor_pi):
    .venv/bin/python teste_pcb_web.py
    .venv/bin/python teste_pcb_web.py --ir-high
    .venv/bin/python teste_pcb_web.py --porta 8080 --limiar 100 --limiar-vermelho 30
    .venv/bin/python teste_pcb_web.py --sem-vcc-ir --forcar-led
"""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import threading
import time

import cv2
import numpy as np
from gpiozero import DigitalInputDevice, DigitalOutputDevice
from picamera2 import Picamera2

# ==============================================================================
# CONFIGURAÇÕES DE HARDWARE E VISÃO COMPUTACIONAL
# ==============================================================================
# Pinos BCM (físicos: 37 -> GPIO 26, 38 -> GPIO 20, 35 -> GPIO 19, 33 -> GPIO 13)
PINOS_LED = (26, 20)
PINO_VCC_IR = 19
PINO_DO_IR = 13

TEMPO_ESTABILIZACAO = 2.0
VOTOS_NECESSARIOS = 7

ROI_NUMERO = (80, 263, 79, 91)
ROI_NAIPE = (73, 353, 76, 90)

LIMIAR_PRESENCA = 100.0
LIMIAR_VERMELHO = 30.0
AREA_MIN = 15.0
LADO = 32

NOMES_VALORES = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]
NOMES_NAIPES_VERMELHOS = ["Copas", "Ouros"]
NOMES_NAIPES_PRETOS = ["Espadas", "Paus"]

HOG_DESCRIPTOR = cv2.HOGDescriptor((LADO, LADO), (16, 16), (8, 8), (8, 8), 9)

PAGINA_HTML = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="utf-8">
  <title>PokerTable - Teste PCB e Câmera</title>
  <style>
    body {
      margin: 0;
      padding: 20px;
      background: #121212;
      color: #f0f0f0;
      font-family: sans-serif;
      display: flex;
      flex-direction: column;
      align-items: center;
    }
    h2 { margin: 0 0 12px 0; font-size: 18px; }
    img {
      border: 2px solid #333;
      border-radius: 6px;
      max-width: 100%;
      height: auto;
      background: #000;
    }
    p { color: #aaa; font-size: 13px; margin-top: 10px; }
  </style>
</head>
<body>
  <h2>Teste de PCB (IR + LEDs 26/20) e Leitura de Cartas</h2>
  <img src="/stream.mjpg" alt="Stream da câmera">
  <p>Azul = ROI Número | Vermelho = ROI Naipe</p>
</body>
</html>
""".encode("utf-8")


class GrupoLEDs:
    def __init__(self, pinos: tuple[int, ...], initial_value: bool = False):
        self.leds: list[DigitalOutputDevice] = []
        try:
            for p in pinos:
                self.leds.append(DigitalOutputDevice(p, initial_value=initial_value))
        except Exception:
            self.close()
            raise

    def on(self) -> None:
        for d in self.leds:
            d.on()

    def off(self) -> None:
        for d in self.leds:
            d.off()

    @property
    def is_active(self) -> bool:
        return any(d.is_active for d in self.leds)

    def close(self) -> None:
        for d in self.leds:
            try:
                d.off()
                d.close()
            except Exception:
                pass
        self.leds.clear()


class BufferStream:
    def __init__(self):
        self.frame_jpeg: bytes | None = None
        self.rodando = True
        self.cond = threading.Condition()

    def atualizar(self, jpeg_bytes: bytes) -> None:
        with self.cond:
            self.frame_jpeg = jpeg_bytes
            self.cond.notify_all()

    def encerrar(self) -> None:
        with self.cond:
            self.rodando = False
            self.cond.notify_all()


class ServidorMJPEG(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def criar_handler(buffer_stream: BufferStream):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(PAGINA_HTML)))
                self.end_headers()
                self.wfile.write(PAGINA_HTML)
                return

            if self.path.startswith("/stream.mjpg"):
                self.send_response(200)
                self.send_header("Age", "0")
                self.send_header("Cache-Control", "no-cache, private")
                self.send_header("Pragma", "no-cache")
                self.send_header(
                    "Content-Type", "multipart/x-mixed-replace; boundary=FRAME"
                )
                self.end_headers()
                try:
                    ultimo_enviado = None
                    while buffer_stream.rodando:
                        with buffer_stream.cond:
                            buffer_stream.cond.wait_for(
                                lambda: (
                                    not buffer_stream.rodando
                                    or (
                                        buffer_stream.frame_jpeg is not None
                                        and buffer_stream.frame_jpeg is not ultimo_enviado
                                    )
                                ),
                                timeout=1.0,
                            )
                            if not buffer_stream.rodando:
                                break
                            frame = buffer_stream.frame_jpeg

                        if frame is None or frame is ultimo_enviado:
                            continue
                        ultimo_enviado = frame

                        self.wfile.write(b"--FRAME\r\n")
                        self.send_header("Content-Type", "image/jpeg")
                        self.send_header("Content-Length", str(len(frame)))
                        self.end_headers()
                        self.wfile.write(frame)
                        self.wfile.write(b"\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return

            self.send_error(404)

    return Handler


def orientar(bruto):
    girado = cv2.rotate(bruto, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return cv2.flip(girado, 1)


def calcular_hog(img):
    return HOG_DESCRIPTOR.compute(img).reshape(1, -1)


def extrair_simbolo(recorte, limiar_presenca: float, limiar_vermelho: float):
    cinza = cv2.cvtColor(recorte, cv2.COLOR_BGR2GRAY)
    brilho = float(cv2.mean(cinza)[0])
    if brilho < limiar_presenca:
        return None, brilho, 0.0

    cinza_blur = cv2.GaussianBlur(cinza, (3, 3), 0)
    _, binaria = cv2.threshold(
        cinza_blur, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU
    )

    contornos = cv2.findContours(binaria, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[
        -2
    ]

    area_max = 0.5 * recorte.shape[0] * recorte.shape[1]
    x_min, y_min, x_max, y_max = 9999, 9999, -1, -1
    achou = False

    for c in contornos:
        a = cv2.contourArea(c)
        if a < AREA_MIN or a > area_max:
            continue
        x, y, w, h = cv2.boundingRect(c)
        x_min = min(x_min, x)
        y_min = min(y_min, y)
        x_max = max(x_max, x + w)
        y_max = max(y_max, y + h)
        achou = True

    if not achou:
        return None, brilho, 0.0

    tinta = binaria[y_min:y_max, x_min:x_max]
    lado_sq = max(tinta.shape[1], tinta.shape[0])
    margem = max(2, lado_sq // 8)

    quadrado = np.zeros((lado_sq + 2 * margem, lado_sq + 2 * margem), dtype=np.uint8)
    ox = margem + (lado_sq - tinta.shape[1]) // 2
    oy = margem + (lado_sq - tinta.shape[0]) // 2
    quadrado[oy : oy + tinta.shape[0], ox : ox + tinta.shape[1]] = tinta

    img_redim = cv2.resize(quadrado, (LADO, LADO), interpolation=cv2.INTER_AREA)

    mascara = binaria[y_min:y_max, x_min:x_max]
    recorte_roi = recorte[y_min:y_max, x_min:x_max]
    b, g, r, _ = cv2.mean(recorte_roi, mask=mascara)
    score_vermelho = float(r - 0.5 * (b + g))
    vermelho = score_vermelho > limiar_vermelho

    return (img_redim, vermelho), brilho, score_vermelho


def prever(modelo, nomes, img) -> str:
    caracteristicas = np.float32(calcular_hog(img))
    _, r = modelo.predict(caracteristicas)
    i = int(r[0][0])
    return nomes[i] if 0 <= i < len(nomes) else "?"


def main():
    parser = argparse.ArgumentParser(
        description="Teste de PCB (IR + 2 LEDs) e Câmera CSI com stream HTTP."
    )
    parser.add_argument(
        "--ir-high",
        action="store_true",
        help="Define o sensor IR como ativo em nível ALTO (padrão: BAIXO).",
    )
    parser.add_argument(
        "--sem-vcc-ir",
        action="store_true",
        help="Não usa GPIO 19 (use se o VCC do IR estiver no 3,3V fixo).",
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="Endereço de escuta do servidor HTTP (padrão: 0.0.0.0).",
    )
    parser.add_argument(
        "--porta",
        type=int,
        default=8080,
        help="Porta HTTP do stream (padrão: 8080).",
    )
    parser.add_argument(
        "--limiar",
        type=float,
        default=LIMIAR_PRESENCA,
        help=f"Limiar de brilho mínimo para presença de símbolo (padrão: {LIMIAR_PRESENCA}).",
    )
    parser.add_argument(
        "--limiar-vermelho",
        type=float,
        default=LIMIAR_VERMELHO,
        help=f"Limiar de R - 0.5*(B+G) para tinta vermelha (padrão: {LIMIAR_VERMELHO}).",
    )
    parser.add_argument(
        "--forcar-led",
        action="store_true",
        help="Mantém os LEDs sempre ligados para facilitar alinhamento no navegador.",
    )
    args = parser.parse_args()

    print("=== TESTE DE PCB (IR + LEDs 26/20) + STREAM NO NAVEGADOR ===", flush=True)

    pasta_modelos = Path(__file__).resolve().parent / "modelos"
    try:
        svm_valores = cv2.ml.SVM_load(str(pasta_modelos / "modelo_valores.xml"))
        svm_vermelhos = cv2.ml.SVM_load(
            str(pasta_modelos / "modelo_naipes_vermelhos.xml")
        )
        svm_pretos = cv2.ml.SVM_load(str(pasta_modelos / "modelo_naipes_pretos.xml"))
        if svm_valores.empty() or svm_vermelhos.empty() or svm_pretos.empty():
            raise FileNotFoundError("Um ou mais arquivos XML estão vazios ou ausentes.")
        print(f"[OK] Modelos SVM carregados de: {pasta_modelos}", flush=True)
    except Exception as e:
        print(f"[ERRO] Falha ao carregar modelos XML: {e}", flush=True)
        sys.exit(1)

    buffer_stream = BufferStream()
    servidor_http = None
    leds = None
    vcc_ir = None
    sensor_ir = None
    cap = None

    try:
        servidor_http = ServidorMJPEG(
            (args.host, args.porta), criar_handler(buffer_stream)
        )
        threading.Thread(target=servidor_http.serve_forever, daemon=True).start()
        print(
            f"[OK] Stream HTTP ativo em http://{args.host}:{args.porta}/ "
            f"(ou http://localhost:{args.porta}/ via túnel SSH)",
            flush=True,
        )

        leds = GrupoLEDs(PINOS_LED, initial_value=args.forcar_led)
        if not args.sem_vcc_ir:
            vcc_ir = DigitalOutputDevice(PINO_VCC_IR, initial_value=True)
        sensor_ir = DigitalInputDevice(
            PINO_DO_IR, pull_up=None, active_state=args.ir_high
        )
        time.sleep(0.15)
        print(
            f"[OK] GPIO pronto | LEDs={PINOS_LED} ({'FORÇADO ON' if args.forcar_led else 'DESLIGADOS'}) | "
            f"VCC_IR={'3.3V fixo' if args.sem_vcc_ir else PINO_VCC_IR} | "
            f"DO_IR={PINO_DO_IR} (active_high={args.ir_high})",
            flush=True,
        )

        cap = Picamera2()
        cap.configure(
            cap.create_video_configuration(main={"size": (640, 480), "format": "RGB888"})
        )
        cap.start()
        time.sleep(0.8)
        print("[OK] Câmera CSI iniciada.", flush=True)
        print("\nAproxime uma carta do leitor (Ctrl+C para encerrar)...\n", flush=True)

        rx, ry, rw, rh = ROI_NUMERO
        nx, ny, nw, nh = ROI_NAIPE

        estado_ir_anterior = None
        momento_entrada = 0.0
        candidata_atual = None
        votos = 0
        carta_confirmada = False
        ultimo_log = 0.0
        ultimo_score_verm = 0.0

        while True:
            carta_presente = sensor_ir.is_active

            if carta_presente != estado_ir_anterior:
                if carta_presente:
                    leds.on()
                    momento_entrada = time.monotonic()
                    print(
                        ">>> [IR] Carta detectada! LEDs LIGADOS. Estabilizando câmera...",
                        flush=True,
                    )
                else:
                    if not args.forcar_led:
                        leds.off()
                    if estado_ir_anterior is not None:
                        print(
                            "--- [IR] Carta removida! LEDs DESLIGADOS. Aguardando próxima carta...\n",
                            flush=True,
                        )
                    else:
                        print("--- [IR] Leitor vazio. LEDs DESLIGADOS.", flush=True)

                candidata_atual = None
                votos = 0
                carta_confirmada = False
                ultimo_log = 0.0
                ultimo_score_verm = 0.0
                estado_ir_anterior = carta_presente

            bruto = cap.capture_array("main")
            frame = orientar(bruto)
            rec_num = frame[ry : ry + rh, rx : rx + rw]
            rec_nai = frame[ny : ny + nh, nx : nx + nw]

            brilho_v = float(cv2.mean(cv2.cvtColor(rec_num, cv2.COLOR_BGR2GRAY))[0])
            brilho_n = float(cv2.mean(cv2.cvtColor(rec_nai, cv2.COLOR_BGR2GRAY))[0])

            texto_status = "Aguardando IR..."
            cor_status = (0, 165, 255)  # Laranja

            if carta_presente:
                if (time.monotonic() - momento_entrada) < TEMPO_ESTABILIZACAO:
                    texto_status = "Estabilizando..."
                    cor_status = (0, 255, 255)
                elif carta_confirmada and candidata_atual is not None:
                    texto_status = (
                        f"CONFIRMADA: {candidata_atual[0]} de {candidata_atual[1]}"
                    )
                    cor_status = (0, 255, 0)
                else:
                    res_v, brilho_v, _ = extrair_simbolo(
                        rec_num, args.limiar, args.limiar_vermelho
                    )
                    res_n, brilho_n, score_verm = extrair_simbolo(
                        rec_nai, args.limiar, args.limiar_vermelho
                    )
                    ultimo_score_verm = score_verm

                    valor = (
                        prever(svm_valores, NOMES_VALORES, res_v[0])
                        if res_v is not None
                        else "?"
                    )
                    naipe = "?"
                    cor_detectada = "-"
                    if res_n is not None:
                        img_n, is_red = res_n
                        cor_detectada = "VERM" if is_red else "PRET"
                        naipe = (
                            prever(svm_vermelhos, NOMES_NAIPES_VERMELHOS, img_n)
                            if is_red
                            else prever(svm_pretos, NOMES_NAIPES_PRETOS, img_n)
                        )

                    if valor != "?" and naipe != "?":
                        leitura = (valor, naipe)
                        if leitura == candidata_atual:
                            votos += 1
                        else:
                            candidata_atual = leitura
                            votos = 1

                        texto_status = (
                            f"Lendo: {valor} de {naipe} ({votos}/{VOTOS_NECESSARIOS})"
                        )
                        cor_status = (0, 255, 255)

                        print(
                            f"    [Leitura {votos}/{VOTOS_NECESSARIOS}] {valor} de {naipe} "
                            f"({cor_detectada}, verm={score_verm:.1f}, "
                            f"brilho={brilho_v:.0f}/{brilho_n:.0f})",
                            flush=True,
                        )

                        if votos >= VOTOS_NECESSARIOS:
                            carta_confirmada = True
                            print(
                                f"\n*** CARTA CONFIRMADA: {valor} de {naipe} ***\n"
                                "    (Afaste a carta para desligar os LEDs e ler a próxima)\n",
                                flush=True,
                            )
                    else:
                        candidata_atual = None
                        votos = 0
                        texto_status = f"Sem simbolo ({valor}/{naipe})"
                        cor_status = (0, 0, 255)
                        agora = time.monotonic()
                        if (agora - ultimo_log) >= 0.5:
                            print(
                                f"    [Sem símbolo] valor={valor}, naipe={naipe} | "
                                f"brilho={brilho_v:.1f}/{brilho_n:.1f} (min={args.limiar}) | "
                                f"verm={score_verm:.1f}",
                                flush=True,
                            )
                            ultimo_log = agora

            frame_debug = frame.copy()
            cv2.rectangle(frame_debug, (rx, ry), (rx + rw, ry + rh), (255, 0, 0), 2)
            cv2.rectangle(frame_debug, (nx, ny), (nx + nw, ny + nh), (0, 0, 255), 2)

            ir_txt = "CARTA" if carta_presente else "VAZIO"
            led_txt = "ON" if leds.is_active else "OFF"
            cv2.putText(
                frame_debug,
                f"IR: {ir_txt} | LEDs: {led_txt}",
                (12, 28),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.7,
                cor_status,
                2,
            )
            cv2.putText(
                frame_debug,
                texto_status,
                (12, 58),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.7,
                cor_status,
                2,
            )
            cv2.putText(
                frame_debug,
                f"B:{brilho_v:.0f}/{brilho_n:.0f} (min:{args.limiar:.0f}) | Verm:{ultimo_score_verm:.0f} (>{args.limiar_vermelho:.0f})",
                (12, 86),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.52,
                (220, 220, 220),
                1,
            )

            ok_jpg, buf = cv2.imencode(
                ".jpg", frame_debug, [int(cv2.IMWRITE_JPEG_QUALITY), 80]
            )
            if ok_jpg:
                buffer_stream.atualizar(buf.tobytes())

            time.sleep(0.03)

    except KeyboardInterrupt:
        print("\nEncerrando teste...", flush=True)
    finally:
        buffer_stream.encerrar()
        if servidor_http is not None:
            servidor_http.shutdown()
            servidor_http.server_close()
        if cap is not None:
            cap.stop()
            cap.close()
        if leds is not None:
            leds.close()
        if vcc_ir is not None:
            vcc_ir.off()
            vcc_ir.close()
        if sensor_ir is not None:
            sensor_ir.close()
        print("[OK] Servidor HTTP, LEDs, IR e câmera encerrados.", flush=True)


if __name__ == "__main__":
    main()
