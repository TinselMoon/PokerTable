#!/usr/bin/env python3
"""Coleta de dataset via navegador com Picamera2, IR, LEDs (GPIO 26 e 20), cor e limite por classe.

Uso (dentro de ~/PokerTable/servidor_pi):
    .venv/bin/python coleta_web.py
    .venv/bin/python coleta_web.py --ir-high
    .venv/bin/python coleta_web.py --max-por-classe 80 --limiar 100 --limiar-vermelho 30
    .venv/bin/python coleta_web.py --sem-vcc-ir   # se o VCC do IR estiver no 3,3V fixo
"""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
from urllib.parse import parse_qs, urlparse

import cv2
import numpy as np
from gpiozero import DigitalInputDevice, DigitalOutputDevice
from picamera2 import Picamera2

# ==============================================================================
# CONFIGURAÇÕES (MANTENHA IGUAL NO scanner_integrado.py)
# ==============================================================================
PINOS_LED = (26, 20)  # físicos: 37 -> GPIO 26, 38 -> GPIO 20
PINO_VCC_IR = 19      # físico: 35
PINO_DO_IR = 13       # físico: 33

TEMPO_ESTABILIZACAO = 0.50
INTERVALO_GRAVACAO = 0.08  # segundos entre fotos da rajada
TAM_RAJADA = 20
MAX_POR_CLASSE = 80

LADO = 32
LIMIAR_PRESENCA = 100.0
LIMIAR_VERMELHO = 30.0
AREA_MIN = 15.0

ROI_NUMERO = (80, 263, 79, 91)
ROI_NAIPE = (73, 353, 76, 90)

CLASSES_VALORES = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]
CLASSES_NAIPES = ["Copas", "Ouros", "Espadas", "Paus"]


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


# ==============================================================================
# PRÉ-PROCESSAMENTO (IDÊNTICO AO scanner_integrado.py)
# ==============================================================================
def orientar(bruto):
    girado = cv2.rotate(bruto, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return cv2.flip(girado, 1)


def extrair_simbolo(recorte, limiar_presenca: float, limiar_vermelho: float):
    """Retorna ((img 32x32, vermelho), brilho, score_vermelho) ou (None, brilho, 0.0)."""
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
    caixa = None
    for c in contornos:
        area = cv2.contourArea(c)
        if area < AREA_MIN or area > area_max:
            continue
        x, y, w, h = cv2.boundingRect(c)
        if caixa is None:
            caixa = (x, y, x + w, y + h)
        else:
            caixa = (
                min(caixa[0], x),
                min(caixa[1], y),
                max(caixa[2], x + w),
                max(caixa[3], y + h),
            )
    if caixa is None:
        return None, brilho, 0.0

    x0, y0, x1, y1 = caixa
    tinta = binaria[y0:y1, x0:x1]
    h, w = tinta.shape
    lado = max(w, h)
    margem = max(2, lado // 8)
    quadrado = np.zeros((lado + 2 * margem, lado + 2 * margem), dtype=np.uint8)
    ox = margem + (lado - w) // 2
    oy = margem + (lado - h) // 2
    quadrado[oy : oy + h, ox : ox + w] = tinta
    img = cv2.resize(quadrado, (LADO, LADO), interpolation=cv2.INTER_AREA)

    b, g, r, _ = cv2.mean(recorte[y0:y1, x0:x1], mask=binaria[y0:y1, x0:x1])
    score_vermelho = float(r - 0.5 * (b + g))
    vermelho = score_vermelho > limiar_vermelho
    return (img, vermelho), brilho, score_vermelho


def contar_imagens(pasta: Path) -> int:
    return len(list(pasta.glob("*.png"))) if pasta.is_dir() else 0


def novo_caminho(pasta: Path) -> Path:
    pasta.mkdir(parents=True, exist_ok=True)
    i = 0
    while (pasta / f"{i}.png").exists():
        i += 1
    return pasta / f"{i}.png"


# ==============================================================================
# INTERFACE WEB (HTML + STREAM MJPEG)
# ==============================================================================
PAGINA_HTML = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="utf-8">
  <title>PokerTable - Coleta de Dataset (Com Cor)</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0; padding: 16px;
      background: #121212; color: #f0f0f0;
      font-family: system-ui, sans-serif;
    }
    .layout {
      display: flex; flex-wrap: wrap; gap: 16px;
      max-width: 1200px; margin: 0 auto; align-items: flex-start;
    }
    .video-box { flex: 1 1 520px; }
    .video-box img {
      width: 100%; max-width: 680px; border: 2px solid #333;
      border-radius: 8px; background: #000; display: block;
    }
    .painel {
      flex: 0 0 360px; background: #1e1e1e; padding: 14px;
      border-radius: 8px; border: 1px solid #2e2e2e;
    }
    h2 { margin: 0 0 10px 0; font-size: 18px; }
    .row { display: flex; gap: 8px; margin-bottom: 10px; }
    button {
      border: none; border-radius: 6px; padding: 9px 10px;
      font-weight: 600; cursor: pointer; color: #fff; background: #37474f;
      font-size: 13px;
    }
    button:hover { filter: brightness(1.12); }
    button.ativo { background: #1976d2; outline: 2px solid #90caf9; }
    button.gravar { background: #2e7d32; flex: 1; font-size: 14px; padding: 12px; }
    button.desfazer { background: #c62828; }
    button.sec { background: #455a64; flex: 1; }
    .grid {
      display: grid; grid-template-columns: repeat(4, 1fr);
      gap: 6px; margin-bottom: 12px;
    }
    .grid.naipes { grid-template-columns: repeat(2, 1fr); }
    .cls-btn { display: flex; flex-direction: column; align-items: center; gap: 2px; }
    .cls-btn small { font-weight: 400; font-size: 11px; color: #cfd8dc; }
    .cls-btn.ok { background: #263238; border: 1px solid #4caf50; }
    .status {
      background: #141414; padding: 10px; border-radius: 6px;
      font-size: 13px; line-height: 1.5; margin-bottom: 10px;
      border: 1px solid #2a2a2a;
    }
    .erro-cor { color: #ff5252; font-weight: 700; }
    .dica { font-size: 12px; color: #9e9e9e; margin-top: 8px; line-height: 1.4; }
  </style>
</head>
<body>
  <div class="layout">
    <div class="video-box">
      <img src="/stream.mjpg" alt="Câmera + Prévia 32x32">
    </div>
    <div class="painel">
      <h2>Coleta com Cor (IR + LEDs 26/20)</h2>
      <div class="row">
        <button id="btn-valores" class="sec" onclick="cmd('modo', 'valores')">1. Valores (13)</button>
        <button id="btn-naipes" class="sec" onclick="cmd('modo', 'naipes')">2. Naipes (4)</button>
      </div>
      <div id="grid-classes" class="grid"></div>
      <div class="row">
        <button class="gravar" onclick="cmd('gravar', '')">Gravar 20 imgs (Espaço)</button>
        <button class="desfazer" onclick="cmd('desfazer', '')">Desfazer (X)</button>
      </div>
      <div class="row">
        <button class="sec" onclick="cmd('inverter_ir', '')">Inverter Lógica IR</button>
      </div>
      <div id="status" class="status">Carregando...</div>
      <div class="dica">
        <b>Atalhos no teclado:</b><br>
        Valores: <code>a 2..9 0(10) j q k</code><br>
        Naipes: <code>c</code>=Copas <code>o</code>=Ouros <code>e</code>=Espadas <code>p</code>=Paus<br>
        <code>Espaço</code>=Gravar rajada | <code>x</code>=Desfazer última rajada<br>
        Mínimo: 10 | Máximo por classe: <span id="lbl-max">80</span> imagens.
      </div>
    </div>
  </div>
  <script>
    const TECLAS_V = {a:"A","2":"2","3":"3","4":"4","5":"5","6":"6","7":"7","8":"8","9":"9","0":"10",j:"J",q:"Q",k:"K"};
    const TECLAS_N = {c:"Copas",o:"Ouros",e:"Espadas",p:"Paus"};
    let modoAtual = "valores";

    async function cmd(acao, valor) {
      await fetch(`/api/cmd?acao=${encodeURIComponent(acao)}&valor=${encodeURIComponent(valor)}`, {method: "POST"});
      atualizarStatus();
    }

    async function atualizarStatus() {
      try {
        const res = await fetch("/api/status");
        const s = await res.json();
        modoAtual = s.modo;

        document.getElementById("lbl-max").textContent = s.max_por_classe;
        document.getElementById("btn-valores").classList.toggle("ativo", s.modo === "valores");
        document.getElementById("btn-naipes").classList.toggle("ativo", s.modo === "naipes");

        const grid = document.getElementById("grid-classes");
        grid.className = s.modo === "naipes" ? "grid naipes" : "grid";
        grid.innerHTML = "";
        for (const cls of s.classes) {
          const qtd = s.contagens[cls] || 0;
          const b = document.createElement("button");
          b.className = "cls-btn" + (s.classe_atual === cls ? " ativo" : "") + (qtd >= s.max_por_classe ? " ok" : "");
          b.innerHTML = `<span>${cls}</span><small>${qtd}/${s.max_por_classe}</small>`;
          b.onclick = () => cmd("classe", cls);
          grid.appendChild(b);
        }

        const corHtml = s.cor_ok
          ? (s.vermelho ? "VERMELHO" : "PRETO")
          : `<span class="erro-cor">COR NÃO BATE COM A CLASSE!</span>`;

        document.getElementById("status").innerHTML =
          `<b>Classe:</b> ${s.classe_atual || "(selecione)"}<br>` +
          `<b>IR:</b> ${s.carta_presente ? "CARTA DETECTADA" : "VAZIO"} (active_high=${s.ir_high}) | <b>LEDs:</b> ${s.led_on ? "ON" : "OFF"}<br>` +
          `<b>Brilho ROI:</b> ${s.brilho.toFixed(1)} (mín ${s.limiar.toFixed(0)})<br>` +
          `<b>Cor tinta:</b> ${corHtml} | <b>Verm:</b> ${s.score_vermelho.toFixed(1)} (mín ${s.limiar_vermelho.toFixed(0)})<br>` +
          `<b>Rajada:</b> ${s.rajada > 0 ? "Gravando... faltam " + s.rajada : "Parada"}<br>` +
          `<b>Aviso:</b> ${s.msg}`;
      } catch (e) {}
    }

    document.addEventListener("keydown", (e) => {
      if (e.code === "Space") {
        e.preventDefault();
        cmd("gravar", "");
        return;
      }
      const k = e.key.toLowerCase();
      if (k === "x") {
        cmd("desfazer", "");
        return;
      }
      const mapa = modoAtual === "valores" ? TECLAS_V : TECLAS_N;
      if (mapa[k]) {
        cmd("classe", mapa[k]);
      }
    });

    atualizarStatus();
    setInterval(atualizarStatus, 350);
  </script>
</body>
</html>
""".encode("utf-8")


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


class ServidorHTTP(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def criar_handler(
    buffer_stream: BufferStream, estado: dict, lock: threading.Lock, raiz_dataset: Path
):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _enviar_json(self, dados: dict):
            corpo = json.dumps(dados, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(PAGINA_HTML)))
                self.end_headers()
                self.wfile.write(PAGINA_HTML)
                return

            if parsed.path == "/api/status":
                with lock:
                    modo = estado["modo"]
                    classes = CLASSES_VALORES if modo == "valores" else CLASSES_NAIPES
                    payload = {
                        "modo": modo,
                        "classes": classes,
                        "classe_atual": estado["classe_atual"],
                        "contagens": dict(estado["contagens"][modo]),
                        "max_por_classe": estado["max_por_classe"],
                        "rajada": estado["rajada"],
                        "carta_presente": estado["carta_presente"],
                        "led_on": estado["led_on"],
                        "ir_high": estado["ir_high"],
                        "brilho": estado["brilho"],
                        "limiar": estado["limiar"],
                        "score_vermelho": estado["score_vermelho"],
                        "limiar_vermelho": estado["limiar_vermelho"],
                        "vermelho": estado["vermelho"],
                        "cor_ok": estado["cor_ok"],
                        "msg": estado["msg"],
                    }
                self._enviar_json(payload)
                return

            if parsed.path == "/stream.mjpg":
                self.send_response(200)
                self.send_header("Age", "0")
                self.send_header("Cache-Control", "no-cache, private")
                self.send_header("Pragma", "no-cache")
                self.send_header(
                    "Content-Type", "multipart/x-mixed-replace; boundary=FRAME"
                )
                self.end_headers()
                try:
                    ultimo = None
                    while buffer_stream.rodando:
                        with buffer_stream.cond:
                            buffer_stream.cond.wait_for(
                                lambda: (
                                    not buffer_stream.rodando
                                    or (
                                        buffer_stream.frame_jpeg is not None
                                        and buffer_stream.frame_jpeg is not ultimo
                                    )
                                ),
                                timeout=1.0,
                            )
                            if not buffer_stream.rodando:
                                break
                            frame = buffer_stream.frame_jpeg
                        if frame is None or frame is ultimo:
                            continue
                        ultimo = frame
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

        def do_POST(self):
            parsed = urlparse(self.path)
            if parsed.path != "/api/cmd":
                self.send_error(404)
                return

            params = parse_qs(parsed.query)
            acao = params.get("acao", [""])[0]
            valor = params.get("valor", [""])[0]

            with lock:
                if acao == "modo" and valor in ("valores", "naipes"):
                    estado["modo"] = valor
                    estado["classe_atual"] = ""
                    estado["rajada"] = 0
                    estado["msg"] = f"Modo alterado para {valor}. Escolha uma classe."

                elif acao == "classe":
                    validas = (
                        CLASSES_VALORES
                        if estado["modo"] == "valores"
                        else CLASSES_NAIPES
                    )
                    if valor in validas:
                        estado["classe_atual"] = valor
                        estado["rajada"] = 0
                        qtd = estado["contagens"][estado["modo"]].get(valor, 0)
                        estado["msg"] = (
                            f"Classe selecionada: {valor} ({qtd}/{estado['max_por_classe']})."
                        )

                elif acao == "gravar":
                    classe = estado["classe_atual"]
                    if not classe:
                        estado["msg"] = "Selecione uma classe antes de gravar."
                    else:
                        modo = estado["modo"]
                        atual = estado["contagens"][modo].get(classe, 0)
                        restantes = estado["max_por_classe"] - atual
                        if restantes <= 0:
                            estado["rajada"] = 0
                            estado["msg"] = (
                                f"{classe} já atingiu o limite de {estado['max_por_classe']} imagens."
                            )
                        else:
                            qtd_gravar = min(TAM_RAJADA, restantes)
                            estado["rajada"] = qtd_gravar
                            estado["lote"] = []
                            estado["lote_modo"] = modo
                            estado["lote_classe"] = classe
                            estado["msg"] = (
                                f"Rajada armada ({qtd_gravar} imgs) para {classe}. "
                                "Aproxime a carta no leitor."
                            )

                elif acao == "desfazer":
                    apagadas = 0
                    for p in estado["lote"]:
                        if p.exists():
                            p.unlink(missing_ok=True)
                            apagadas += 1
                    lm = estado["lote_modo"]
                    lc = estado["lote_classe"]
                    if lm and lc:
                        estado["contagens"][lm][lc] = contar_imagens(
                            raiz_dataset / lm / lc
                        )
                    estado["lote"] = []
                    estado["rajada"] = 0
                    estado["msg"] = f"Desfeito: {apagadas} imagens removidas."

                elif acao == "inverter_ir":
                    estado["inverter_ir_req"] = True
                    estado["msg"] = "Invertendo lógica do sensor IR..."

            self._enviar_json({"ok": True})

    return Handler


def main():
    parser = argparse.ArgumentParser(
        description="Coleta de dataset via navegador com Picamera2, IR, LEDs (GPIO 26 e 20) e validação de cor."
    )
    parser.add_argument(
        "--modo",
        choices=("valores", "naipes"),
        default="valores",
        help="Modo inicial de coleta (padrão: valores).",
    )
    parser.add_argument(
        "--ir-high",
        action="store_true",
        help="Define o sensor IR como ativo em nível ALTO (padrão: BAIXO).",
    )
    parser.add_argument(
        "--sem-vcc-ir",
        action="store_true",
        help="Não usa GPIO 19 (use se o VCC do IR estiver ligado no pino 3,3V fixo).",
    )
    parser.add_argument(
        "--limiar",
        type=float,
        default=LIMIAR_PRESENCA,
        help=f"Limiar de brilho mínimo na ROI (padrão: {LIMIAR_PRESENCA}).",
    )
    parser.add_argument(
        "--limiar-vermelho",
        type=float,
        default=LIMIAR_VERMELHO,
        help=f"Limiar de R - 0.5*(B+G) para detectar tinta vermelha (padrão: {LIMIAR_VERMELHO}).",
    )
    parser.add_argument(
        "--max-por-classe",
        type=int,
        default=MAX_POR_CLASSE,
        help=f"Limite máximo de imagens por classe (padrão: {MAX_POR_CLASSE}).",
    )
    parser.add_argument(
        "--dataset",
        default=str(Path(__file__).resolve().parent.parent / "dataset"),
        help="Pasta onde salvar o dataset (padrão: ~/PokerTable/dataset).",
    )
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--porta", type=int, default=8080)
    args = parser.parse_args()

    raiz_dataset = Path(args.dataset).resolve()
    print("=== COLETA WEB COM COR (IR + LEDs 26/20) ===", flush=True)
    print(
        f"[INFO] Pasta do dataset: {raiz_dataset} | Limite por classe: {args.max_por_classe}",
        flush=True,
    )

    lock = threading.Lock()
    estado = {
        "modo": args.modo,
        "classe_atual": "",
        "rajada": 0,
        "lote": [],
        "lote_modo": "",
        "lote_classe": "",
        "max_por_classe": max(1, args.max_por_classe),
        "contagens": {
            "valores": {
                c: contar_imagens(raiz_dataset / "valores" / c) for c in CLASSES_VALORES
            },
            "naipes": {
                c: contar_imagens(raiz_dataset / "naipes" / c) for c in CLASSES_NAIPES
            },
        },
        "carta_presente": False,
        "led_on": False,
        "ir_high": args.ir_high,
        "inverter_ir_req": False,
        "brilho": 0.0,
        "limiar": args.limiar,
        "score_vermelho": 0.0,
        "limiar_vermelho": args.limiar_vermelho,
        "vermelho": False,
        "cor_ok": True,
        "msg": "Escolha a classe no navegador e aproxime a carta.",
    }

    buffer_stream = BufferStream()
    servidor_http = None
    led = None
    vcc_ir = None
    sensor_ir = None
    cap = None

    try:
        servidor_http = ServidorHTTP(
            (args.host, args.porta),
            criar_handler(buffer_stream, estado, lock, raiz_dataset),
        )
        threading.Thread(target=servidor_http.serve_forever, daemon=True).start()
        print(
            f"[OK] Interface web em http://{args.host}:{args.porta}/ "
            f"(ou http://localhost:{args.porta}/ via túnel SSH)",
            flush=True,
        )

        led = GrupoLEDs(PINOS_LED, initial_value=False)
        if not args.sem_vcc_ir:
            vcc_ir = DigitalOutputDevice(PINO_VCC_IR, initial_value=True)
        sensor_ir = DigitalInputDevice(
            PINO_DO_IR, pull_up=None, active_state=args.ir_high
        )
        time.sleep(0.15)
        print(
            f"[OK] GPIO pronto | LEDs={PINOS_LED} | VCC_IR={PINO_VCC_IR} | DO_IR={PINO_DO_IR}",
            flush=True,
        )

        cap = Picamera2()
        cap.configure(
            cap.create_video_configuration(main={"size": (640, 480), "format": "RGB888"})
        )
        cap.start()
        time.sleep(0.8)
        print("[OK] Câmera CSI pronta. Ctrl+C para encerrar.\n", flush=True)

        estado_ir_anterior = None
        momento_entrada = 0.0
        ultima_gravacao = 0.0

        while True:
            with lock:
                pediu_inverter = estado["inverter_ir_req"]
                if pediu_inverter:
                    estado["inverter_ir_req"] = False
                    estado["ir_high"] = not estado["ir_high"]
                    novo_active = estado["ir_high"]

            if pediu_inverter:
                sensor_ir.close()
                sensor_ir = DigitalInputDevice(
                    PINO_DO_IR, pull_up=None, active_state=novo_active
                )
                estado_ir_anterior = None
                print(
                    f"[CONFIG] Lógica IR invertida (active_high={novo_active})",
                    flush=True,
                )

            carta_presente = sensor_ir.is_active
            if carta_presente != estado_ir_anterior:
                if carta_presente:
                    led.on()
                    momento_entrada = time.monotonic()
                    print(">>> [IR] Carta detectada -> LEDs LIGADOS", flush=True)
                else:
                    led.off()
                    print("--- [IR] Carta removida -> LEDs DESLIGADOS", flush=True)
                estado_ir_anterior = carta_presente

            estabilizado = (
                carta_presente
                and (time.monotonic() - momento_entrada) >= TEMPO_ESTABILIZACAO
            )

            bruto = cap.capture_array("main")
            frame = orientar(bruto)

            with lock:
                modo = estado["modo"]
                classe_atual = estado["classe_atual"]
                rajada = estado["rajada"]
                limiar = estado["limiar"]
                limiar_v = estado["limiar_vermelho"]
                max_por_classe = estado["max_por_classe"]
                qtd_atual = (
                    estado["contagens"][modo].get(classe_atual, 0)
                    if classe_atual
                    else 0
                )

            x, y, w, h = ROI_NUMERO if modo == "valores" else ROI_NAIPE
            recorte = frame[y : y + h, x : x + w]

            resultado, brilho, score_vermelho = extrair_simbolo(
                recorte, limiar, limiar_v
            )
            ok = resultado is not None
            img_simbolo, vermelho = resultado if ok else (None, False)

            cor_ok = True
            if ok and modo == "naipes" and classe_atual:
                cor_ok = vermelho == (classe_atual in ("Copas", "Ouros"))

            agora = time.monotonic()
            if (
                rajada > 0
                and estabilizado
                and ok
                and cor_ok
                and classe_atual
                and qtd_atual < max_por_classe
                and (agora - ultima_gravacao) >= INTERVALO_GRAVACAO
            ):
                destino = novo_caminho(raiz_dataset / modo / classe_atual)
                cv2.imwrite(str(destino), img_simbolo)
                ultima_gravacao = agora
                with lock:
                    estado["lote"].append(destino)
                    novo_total = estado["contagens"][modo].get(classe_atual, 0) + 1
                    estado["contagens"][modo][classe_atual] = novo_total
                    estado["rajada"] = max(0, estado["rajada"] - 1)
                    if novo_total >= estado["max_por_classe"]:
                        estado["rajada"] = 0

                    restam = estado["rajada"]
                    if restam == 0:
                        estado["msg"] = (
                            f"Rajada concluída! {classe_atual}: "
                            f"{novo_total}/{estado['max_por_classe']} imagens."
                        )
                        print(
                            f"[OK] Rajada salva: {modo}/{classe_atual} "
                            f"(total={novo_total}/{estado['max_por_classe']})",
                            flush=True,
                        )
                    else:
                        estado["msg"] = (
                            f"Gravando {classe_atual} ({novo_total}/{estado['max_por_classe']})... "
                            f"faltam {restam}"
                        )

            with lock:
                estado["carta_presente"] = carta_presente
                estado["led_on"] = led.is_active
                estado["brilho"] = brilho
                estado["score_vermelho"] = score_vermelho
                estado["vermelho"] = vermelho
                estado["cor_ok"] = cor_ok
                rajada_atual = estado["rajada"]

            # Imagem composta: câmera + painel lateral com prévia 32x32
            tela = frame.copy()
            cor_roi = (255, 0, 0) if modo == "valores" else (0, 0, 255)
            cv2.rectangle(tela, (x, y), (x + w, y + h), cor_roi, 2)

            painel = np.full((tela.shape[0], 200, 3), 24, dtype=np.uint8)
            cv2.putText(
                painel,
                "SIMBOLO 32x32",
                (18, 28),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (220, 220, 220),
                1,
            )

            previa = np.zeros((160, 160), dtype=np.uint8)
            if ok and estabilizado:
                previa = cv2.resize(
                    img_simbolo, (160, 160), interpolation=cv2.INTER_NEAREST
                )
            painel[40:200, 20:180] = cv2.cvtColor(previa, cv2.COLOR_GRAY2BGR)
            cv2.rectangle(painel, (20, 40), (180, 200), (90, 90, 90), 1)

            def escrever(texto, y_pos, cor):
                cv2.putText(
                    painel, texto, (12, y_pos), cv2.FONT_HERSHEY_SIMPLEX, 0.48, cor, 1
                )

            escrever(f"Modo: {modo}", 230, (255, 255, 0))
            escrever(f"Classe: {classe_atual or '-'}", 254, (255, 255, 0))
            escrever(
                f"IR: {'CARTA' if carta_presente else 'VAZIO'}",
                286,
                (0, 255, 0) if carta_presente else (0, 165, 255),
            )
            escrever(
                f"LEDs: {'ON' if led.is_active else 'OFF'}",
                310,
                (0, 255, 0) if led.is_active else (160, 160, 160),
            )
            escrever(f"Brilho: {brilho:.0f}", 342, (220, 220, 220))
            escrever(
                f"Verm: {score_vermelho:.1f} (>{limiar_v:.0f})", 366, (220, 220, 220)
            )

            if not carta_presente:
                escrever("Aproxime carta", 400, (0, 165, 255))
            elif not estabilizado:
                escrever("Estabilizando...", 400, (0, 255, 255))
            elif ok:
                cor_txt = "VERMELHO" if vermelho else "PRETO"
                escrever(f"OK ({cor_txt})", 400, (0, 255, 0))
            else:
                escrever("Sem simbolo", 400, (0, 0, 255))

            if not cor_ok:
                escrever("COR ERRADA!", 428, (0, 0, 255))
            if rajada_atual > 0:
                escrever(f"GRAVANDO: {rajada_atual}", 460, (0, 255, 255))

            composta = np.hstack([tela, painel])
            ok_jpg, buf = cv2.imencode(
                ".jpg", composta, [int(cv2.IMWRITE_JPEG_QUALITY), 80]
            )
            if ok_jpg:
                buffer_stream.atualizar(buf.tobytes())

            time.sleep(0.02)

    except KeyboardInterrupt:
        print("\nEncerrando coleta...", flush=True)
    finally:
        buffer_stream.encerrar()
        if servidor_http is not None:
            servidor_http.shutdown()
            servidor_http.server_close()
        if cap is not None:
            cap.stop()
            cap.close()
        if led is not None:
            led.close()
        if vcc_ir is not None:
            vcc_ir.off()
            vcc_ir.close()
        if sensor_ir is not None:
            sensor_ir.close()
        print("[OK] Tudo encerrado com segurança.", flush=True)


if __name__ == "__main__":
    main()
