#!/usr/bin/env python3
"""Bateria de testes de precisão e margem de erro do scanner de cartas.

Uso (dentro de ~/PokerTable/servidor_pi):
    # Modo interativo (passe cartas aleatórias e confirme com Enter ou digite a real):
    .venv/bin/python teste_margem_erro.py

    # Modo repetição automática de uma mesma carta (sem precisar digitar):
    .venv/bin/python teste_margem_erro.py --carta Ac --repeticoes 20

    # Opções úteis:
    .venv/bin/python teste_margem_erro.py --ir-high --sem-vcc-ir --timeout 8.0
"""

import argparse
from collections import Counter
import csv
from datetime import datetime
import math
from pathlib import Path
import statistics
import sys
import time

import cv2
import numpy as np
from gpiozero import DigitalInputDevice, DigitalOutputDevice
from picamera2 import Picamera2

# ==============================================================================
# CONFIGURAÇÕES (IDÊNTICAS AO scanner_integrado.py)
# ==============================================================================
PINOS_LED = (26, 20)  # físicos: 37 -> GPIO 26, 38 -> GPIO 20
PINO_VCC_IR = 19      # físico: 35
PINO_DO_IR = 13       # físico: 33

TEMPO_ESTABILIZACAO = 2.0
VOTOS_NECESSARIOS = 7
TIMEOUT_PADRAO = 8.0  # segundos máximos após estabilizar antes de contar timeout

ROI_NUMERO = (74, 259, 82, 91)
ROI_NAIPE = (72, 353, 73, 86)

LIMIAR_PRESENCA = 100.0
LIMIAR_VERMELHO = 30.0
AREA_MIN = 15.0
LADO = 32

NOMES_VALORES = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]
NOMES_NAIPES_VERMELHOS = ["Copas", "Ouros"]
NOMES_NAIPES_PRETOS = ["Espadas", "Paus"]

MAPA_NAIPE_ENTRADA = {
    "c": "Copas",
    "copas": "Copas",
    "o": "Ouros",
    "ouros": "Ouros",
    "e": "Espadas",
    "espadas": "Espadas",
    "p": "Paus",
    "paus": "Paus",
}

HOG_DESCRIPTOR = cv2.HOGDescriptor((LADO, LADO), (16, 16), (8, 8), (8, 8), 9)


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

    def close(self) -> None:
        for d in self.leds:
            try:
                d.off()
                d.close()
            except Exception:
                pass
        self.leds.clear()


# ==============================================================================
# VISÃO COMPUTACIONAL (CÓPIA FIEL DO scanner_integrado.py)
# ==============================================================================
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


# ==============================================================================
# UTILITÁRIOS DE ENTRADA E ESTATÍSTICA
# ==============================================================================
def interpretar_carta(texto: str) -> tuple[str, str] | None:
    """Aceita formatos como 'Ac', '10e', 'kp', '7o', 'A Copas', '10 de Espadas'."""
    limpo = texto.strip().lower().replace(" de ", " ")
    if not limpo:
        return None

    partes = limpo.split()
    if len(partes) == 2:
        val_bruto, naipe_bruto = partes[0].upper(), partes[1]
    elif len(partes) == 1:
        s = partes[0]
        if s.startswith("10"):
            val_bruto, naipe_bruto = "10", s[2:]
        else:
            val_bruto, naipe_bruto = s[:1].upper(), s[1:]
    else:
        return None

    if val_bruto == "T":
        val_bruto = "10"

    naipe = MAPA_NAIPE_ENTRADA.get(naipe_bruto)
    if val_bruto not in NOMES_VALORES or naipe is None:
        return None
    return val_bruto, naipe


def formatar_carta(carta: tuple[str, str] | None) -> str:
    if carta is None:
        return "TIMEOUT"
    return f"{carta[0]} de {carta[1]}"


def eh_vermelho(naipe: str) -> bool:
    return naipe in ("Copas", "Ouros")


def intervalo_wilson(erros: int, total: int, z: float = 1.959964) -> tuple[float, float, float]:
    """Retorna (taxa_erro, limite_inferior, limite_superior) no IC 95% de Wilson."""
    if total <= 0:
        return 0.0, 0.0, 0.0
    p = erros / total
    denom = 1.0 + (z * z) / total
    centro = (p + (z * z) / (2.0 * total)) / denom
    meia_larg = (z / denom) * math.sqrt((p * (1.0 - p)) / total + (z * z) / (4.0 * total * total))
    return p, max(0.0, centro - meia_larg), min(1.0, centro + meia_larg)


def salvar_frame_erro(
    pasta_saida: Path,
    idx: int,
    frame,
    esperada: tuple[str, str],
    lida: tuple[str, str] | None,
    brilho_v: float,
    brilho_n: float,
    score_v: float,
) -> Path | None:
    if frame is None:
        return None
    img = frame.copy()
    rx, ry, rw, rh = ROI_NUMERO
    nx, ny, nw, nh = ROI_NAIPE
    cv2.rectangle(img, (rx, ry), (rx + rw, ry + rh), (255, 0, 0), 2)
    cv2.rectangle(img, (nx, ny), (nx + nw, ny + nh), (0, 0, 255), 2)
    cv2.putText(
        img,
        f"ESP: {esperada[0]} {esperada[1]}",
        (10, 26),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        (0, 255, 0),
        2,
    )
    txt_lida = f"{lida[0]} {lida[1]}" if lida else "TIMEOUT"
    cv2.putText(
        img,
        f"LIDO: {txt_lida}",
        (10, 54),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        (0, 0, 255),
        2,
    )
    cv2.putText(
        img,
        f"B:{brilho_v:.0f}/{brilho_n:.0f} Verm:{score_v:.1f}",
        (10, 82),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.55,
        (230, 230, 230),
        1,
    )
    nome = f"erro_{idx:03d}_esp_{esperada[0]}_{esperada[1]}_lido_{txt_lida.replace(' ', '_')}.jpg"
    caminho = pasta_saida / nome
    cv2.imwrite(str(caminho), img)
    return caminho


# ==============================================================================
# LEITURA DE UMA CARTA PELO HARDWARE
# ==============================================================================
def esperar_leitor_vazio(sensor_ir: DigitalInputDevice, leds: GrupoLEDs) -> None:
    leds.off()
    if sensor_ir.is_active:
        print("  -> Retire a carta atual do leitor...", flush=True)
        while sensor_ir.is_active:
            time.sleep(0.03)
        time.sleep(0.15)


def ler_uma_carta(
    cap: Picamera2,
    sensor_ir: DigitalInputDevice,
    leds: GrupoLEDs,
    modelos: tuple,
    limiar_presenca: float,
    limiar_vermelho: float,
    timeout: float,
) -> dict:
    """Aguarda a carta entrar no IR, liga LEDs, estabiliza e faz a votação."""
    svm_valores, svm_vermelhos, svm_pretos = modelos
    rx, ry, rw, rh = ROI_NUMERO
    nx, ny, nw, nh = ROI_NAIPE

    # 1. Aguarda aproximação da carta no sensor IR
    while not sensor_ir.is_active:
        time.sleep(0.02)

    leds.on()
    t_inicio = time.monotonic()
    print(f"  [IR] Carta detectada! Estabilizando ({TEMPO_ESTABILIZACAO:.1f}s)...", flush=True)

    # 2. Estabilização da câmera com LEDs ligados
    while (time.monotonic() - t_inicio) < TEMPO_ESTABILIZACAO:
        if not sensor_ir.is_active:
            leds.off()
            return {"status": "REMOVIDA_CEDO"}
        cap.capture_array("main")
        time.sleep(0.03)

    # 3. Votação (7 frames idênticos seguidos)
    t_votacao = time.monotonic()
    candidata = None
    votos = 0
    ultimo_frame = None
    ultimo_bv, ultimo_bn, ultimo_sv = 0.0, 0.0, 0.0

    while (time.monotonic() - t_votacao) <= timeout:
        if not sensor_ir.is_active:
            leds.off()
            return {"status": "REMOVIDA_CEDO"}

        bruto = cap.capture_array("main")
        frame = orientar(bruto)
        ultimo_frame = frame

        rec_num = frame[ry : ry + rh, rx : rx + rw]
        rec_nai = frame[ny : ny + nh, nx : nx + nw]

        res_v, bv, _ = extrair_simbolo(rec_num, limiar_presenca, limiar_vermelho)
        res_n, bn, sv = extrair_simbolo(rec_nai, limiar_presenca, limiar_vermelho)
        ultimo_bv, ultimo_bn, ultimo_sv = bv, bn, sv

        valor = (
            prever(svm_valores, NOMES_VALORES, res_v[0])
            if res_v is not None
            else "?"
        )
        naipe = "?"
        if res_n is not None:
            img_n, is_red = res_n
            naipe = (
                prever(svm_vermelhos, NOMES_NAIPES_VERMELHOS, img_n)
                if is_red
                else prever(svm_pretos, NOMES_NAIPES_PRETOS, img_n)
            )

        if valor != "?" and naipe != "?":
            leitura = (valor, naipe)
            if leitura == candidata:
                votos += 1
            else:
                candidata = leitura
                votos = 1

            if votos >= VOTOS_NECESSARIOS:
                tempo_total = time.monotonic() - t_inicio
                tempo_leitura = time.monotonic() - t_votacao
                leds.off()
                return {
                    "status": "OK",
                    "lida": leitura,
                    "tempo_total": tempo_total,
                    "tempo_leitura": tempo_leitura,
                    "brilho_num": bv,
                    "brilho_naipe": bn,
                    "score_verm": sv,
                    "frame": frame,
                }
        else:
            candidata = None
            votos = 0

        time.sleep(0.03)

    # Timeout atingido sem confirmar 7 votos
    tempo_total = time.monotonic() - t_inicio
    leds.off()
    return {
        "status": "TIMEOUT",
        "lida": None,
        "tempo_total": tempo_total,
        "tempo_leitura": timeout,
        "brilho_num": ultimo_bv,
        "brilho_naipe": ultimo_bn,
        "score_verm": ultimo_sv,
        "frame": ultimo_frame,
    }


# ==============================================================================
# RELATÓRIO E EXPORTAÇÃO CSV
# ==============================================================================
def imprimir_relatorio(registros: list[dict], caminho_csv: Path) -> None:
    print("\n" + "=" * 64)
    print("              RELATÓRIO FINAL — MARGEM DE ERRO")
    print("=" * 64)

    n = len(registros)
    if n == 0:
        print("Nenhum teste válido registrado.")
        return

    acertos = sum(1 for r in registros if r["exato_ok"])
    erros = n - acertos
    timeouts = sum(1 for r in registros if r["status"] == "TIMEOUT")
    err_valor = sum(1 for r in registros if r["status"] == "OK" and not r["valor_ok"])
    err_naipe = sum(1 for r in registros if r["status"] == "OK" and not r["naipe_ok"])
    err_cor = sum(1 for r in registros if r["status"] == "OK" and not r["cor_ok"])
    err_forma_naipe = sum(
        1
        for r in registros
        if r["status"] == "OK" and r["cor_ok"] and not r["naipe_ok"]
    )
    err_ambos = sum(
        1
        for r in registros
        if r["status"] == "OK" and not r["valor_ok"] and not r["naipe_ok"]
    )

    taxa_acerto = 100.0 * acertos / n
    p_err, ic_inf, ic_sup = intervalo_wilson(erros, n)
    margem_meia = 0.5 * (ic_sup - ic_inf)

    tempos = [r["tempo_total_s"] for r in registros if r["status"] == "OK"]
    tempo_medio = statistics.mean(tempos) if tempos else 0.0

    print(f"Total de leituras avaliadas : {n}")
    print(f"Acertos exatos              : {acertos}/{n} ({taxa_acerto:.2f}%)")
    print(f"Erros totais                : {erros}/{n} ({p_err * 100:.2f}%)")
    print(
        f"IC 95% da taxa de erro      : [{ic_inf * 100:.2f}%, {ic_sup * 100:.2f}%] "
        f"(margem ±{margem_meia * 100:.2f} p.p.)"
    )
    print(f"Tempo médio de confirmação  : {tempo_medio:.2f}s (inclui {TEMPO_ESTABILIZACAO:.1f}s de estabilização)")

    print("\n--- Detalhamento dos erros ---")
    print(f"  Erro no VALOR             : {err_valor}")
    print(f"  Erro no NAIPE (total)     : {err_naipe}")
    print(f"    - por COR (verm/preto)  : {err_cor}")
    print(f"    - por FORMA (mesma cor) : {err_forma_naipe}")
    print(f"  Erro em AMBOS (val+naipe) : {err_ambos}")
    print(f"  Falha por TIMEOUT         : {timeouts}")

    confusoes = Counter(
        (r["esperada"], r["lida"]) for r in registros if not r["exato_ok"]
    )
    if confusoes:
        print("\n--- Pares mais confundidos (Esperado -> Lido) ---")
        for (esp, lida), qtd in confusoes.most_common(15):
            print(f"  {esp:<16} -> {lida:<16} : {qtd}x")

    print(f"\nCSV salvo em: {caminho_csv}")
    print("=" * 64)


def salvar_csv(registros: list[dict], caminho_csv: Path) -> None:
    campos = [
        "idx",
        "timestamp",
        "esperada",
        "lida",
        "status",
        "exato_ok",
        "valor_ok",
        "naipe_ok",
        "cor_ok",
        "tempo_total_s",
        "tempo_leitura_s",
        "brilho_num",
        "brilho_naipe",
        "score_verm",
        "arquivo_erro",
    ]
    with caminho_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=campos)
        writer.writeheader()
        writer.writerows(registros)


# ==============================================================================
# MAIN
# ==============================================================================
def main():
    parser = argparse.ArgumentParser(
        description="Bateria de testes para medir a margem de erro do scanner de cartas."
    )
    parser.add_argument(
        "--carta",
        default="",
        help="Modo repetição: testa sempre esta carta (ex.: Ac, 10e, kp, 7o).",
    )
    parser.add_argument(
        "--repeticoes",
        type=int,
        default=20,
        help="Número de leituras no modo --carta (padrão: 20).",
    )
    parser.add_argument("--ir-high", action="store_true", help="IR ativo em nível ALTO.")
    parser.add_argument(
        "--sem-vcc-ir",
        action="store_true",
        help="Não controla GPIO 19 (use se VCC do IR estiver no 3,3V fixo).",
    )
    parser.add_argument("--limiar", type=float, default=LIMIAR_PRESENCA)
    parser.add_argument("--limiar-vermelho", type=float, default=LIMIAR_VERMELHO)
    parser.add_argument("--timeout", type=float, default=TIMEOUT_PADRAO)
    args = parser.parse_args()

    carta_fixa = None
    if args.carta:
        carta_fixa = interpretar_carta(args.carta)
        if carta_fixa is None:
            print(
                f"[ERRO] Carta inválida em --carta: '{args.carta}'. "
                "Use: valor (A,2..10,J,Q,K) + naipe (c=Copas, o=Ouros, e=Espadas, p=Paus). Ex.: Ac, 10e, kp."
            )
            sys.exit(1)

    # 1. Carregar modelos SVM
    base_dir = Path(__file__).resolve().parent
    pasta_modelos = base_dir / "modelos"
    try:
        svm_valores = cv2.ml.SVM_load(str(pasta_modelos / "modelo_valores.xml"))
        svm_vermelhos = cv2.ml.SVM_load(
            str(pasta_modelos / "modelo_naipes_vermelhos.xml")
        )
        svm_pretos = cv2.ml.SVM_load(str(pasta_modelos / "modelo_naipes_pretos.xml"))
        if svm_valores.empty() or svm_vermelhos.empty() or svm_pretos.empty():
            raise FileNotFoundError("Um ou mais arquivos XML estão vazios ou ausentes.")
        modelos = (svm_valores, svm_vermelhos, svm_pretos)
        print(f"[OK] Modelos carregados de {pasta_modelos}", flush=True)
    except Exception as e:
        print(f"[ERRO] Falha ao carregar modelos XML: {e}", flush=True)
        sys.exit(1)

    # Pasta para CSV e fotos dos erros
    carimbo = datetime.now().strftime("%Y%m%d_%H%M%S")
    pasta_saida = base_dir / "benchmark_resultados" / f"teste_{carimbo}"
    pasta_saida.mkdir(parents=True, exist_ok=True)
    caminho_csv = pasta_saida / "resultados.csv"

    leds = None
    vcc_ir = None
    sensor_ir = None
    cap = None
    registros: list[dict] = []

    try:
        leds = GrupoLEDs(PINOS_LED, initial_value=False)
        if not args.sem_vcc_ir:
            vcc_ir = DigitalOutputDevice(PINO_VCC_IR, initial_value=True)
        sensor_ir = DigitalInputDevice(
            PINO_DO_IR, pull_up=None, active_state=args.ir_high
        )
        time.sleep(0.15)

        cap = Picamera2()
        cap.configure(
            cap.create_video_configuration(main={"size": (640, 480), "format": "RGB888"})
        )
        cap.start()
        time.sleep(0.8)

        print(
            f"[OK] Hardware pronto | LEDs={PINOS_LED} | "
            f"Estabilização={TEMPO_ESTABILIZACAO}s | Votos={VOTOS_NECESSARIOS}",
            flush=True,
        )
        if carta_fixa:
            print(
                f"\n=== MODO REPETIÇÃO: {formatar_carta(carta_fixa)} ({args.repeticoes}x) ==="
            )
            print("Aproxime e retire a carta a cada leitura (Ctrl+C para encerrar antes).\n")
        else:
            print("\n=== MODO INTERATIVO (BARALHO LIVRE) ===")
            print("Passe qualquer carta no leitor. Após ler, confirme no teclado:")
            print("  [Enter]       -> Leitura CORRETA")
            print("  [carta real]  -> Leitura ERRADA (ex: Ac, 10e, kp, 7o | c=Copas o=Ouros e=Espadas p=Paus)")
            print("  [r]           -> Descartar tentativa (carta mal encaixada)")
            print("  [fim]         -> Encerrar e exibir relatório\n")

        idx = 0
        while True:
            if carta_fixa and idx >= args.repeticoes:
                break

            esperar_leitor_vazio(sensor_ir, leds)

            alvo_txt = (
                f"[{idx + 1}/{args.repeticoes}] Aproxime: {formatar_carta(carta_fixa)}"
                if carta_fixa
                else f"[Teste #{idx + 1}] Aproxime a próxima carta no leitor..."
            )
            print(alvo_txt, flush=True)

            res = ler_uma_carta(
                cap,
                sensor_ir,
                leds,
                modelos,
                args.limiar,
                args.limiar_vermelho,
                args.timeout,
            )

            if res["status"] == "REMOVIDA_CEDO":
                print("  [AVISO] Carta removida antes de concluir a leitura. Repita.\n")
                continue

            lida = res["lida"]
            if res["status"] == "OK":
                print(
                    f"  >>> LIDO: {formatar_carta(lida)} "
                    f"({res['tempo_total']:.2f}s | B:{res['brilho_num']:.0f}/{res['brilho_naipe']:.0f} "
                    f"| Verm:{res['score_verm']:.1f})",
                    flush=True,
                )
            else:
                print(
                    f"  >>> TIMEOUT após {args.timeout:.1f}s "
                    f"(B:{res['brilho_num']:.0f}/{res['brilho_naipe']:.0f} | Verm:{res['score_verm']:.1f})",
                    flush=True,
                )

            # Define qual era a carta esperada
            if carta_fixa:
                esperada = carta_fixa
            else:
                encerrar = False
                descartar = False
                esperada = None

                while True:
                    prompt = (
                        "  Correto? [Enter=SIM | digite carta real | r=refazer | fim]: "
                        if lida is not None
                        else "  Qual era a carta real? [digite ex: 10e | r=refazer | fim]: "
                    )
                    resp = input(prompt).strip()

                    if resp.lower() == "fim":
                        encerrar = True
                        break
                    if resp.lower() == "r":
                        descartar = True
                        break
                    if resp == "" and lida is not None:
                        esperada = lida
                        break

                    parsed = interpretar_carta(resp)
                    if parsed is not None:
                        esperada = parsed
                        break
                    print("  Entrada inválida. Use valor + inicial do naipe (c/o/e/p), ex.: Ac, 10e, kp, 7o.")

                if encerrar:
                    break
                if descartar or esperada is None:
                    print("  Tentativa descartada.\n")
                    continue

            idx += 1
            valor_ok = lida is not None and lida[0] == esperada[0]
            naipe_ok = lida is not None and lida[1] == esperada[1]
            cor_ok = lida is not None and (eh_vermelho(lida[1]) == eh_vermelho(esperada[1]))
            exato_ok = valor_ok and naipe_ok

            arq_erro = ""
            if exato_ok:
                print(f"  [OK] Acerto ({idx})\n", flush=True)
            else:
                caminho_img = salvar_frame_erro(
                    pasta_saida,
                    idx,
                    res["frame"],
                    esperada,
                    lida,
                    res["brilho_num"],
                    res["brilho_naipe"],
                    res["score_verm"],
                )
                arq_erro = caminho_img.name if caminho_img else ""
                print(
                    f"  [ERRO] Esperado: {formatar_carta(esperada)} | "
                    f"Lido: {formatar_carta(lida)} (foto salva: {arq_erro})\n",
                    flush=True,
                )

            registros.append(
                {
                    "idx": idx,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                    "esperada": formatar_carta(esperada),
                    "lida": formatar_carta(lida),
                    "status": res["status"],
                    "exato_ok": int(exato_ok),
                    "valor_ok": int(valor_ok),
                    "naipe_ok": int(naipe_ok),
                    "cor_ok": int(cor_ok),
                    "tempo_total_s": round(res["tempo_total"], 3),
                    "tempo_leitura_s": round(res["tempo_leitura"], 3),
                    "brilho_num": round(res["brilho_num"], 1),
                    "brilho_naipe": round(res["brilho_naipe"], 1),
                    "score_verm": round(res["score_verm"], 1),
                    "arquivo_erro": arq_erro,
                }
            )
            salvar_csv(registros, caminho_csv)

    except KeyboardInterrupt:
        print("\nTeste interrompido pelo usuário.", flush=True)
    finally:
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

        if registros:
            salvar_csv(registros, caminho_csv)
            imprimir_relatorio(registros, caminho_csv)
        else:
            print("\nEncerrado sem leituras registradas.")


if __name__ == "__main__":
    main()
