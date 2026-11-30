#!/usr/bin/env python3
"""Calibrador interativo de ROI_NUMERO e ROI_NAIPE via navegador.

Uso (dentro de ~/PokerTable/servidor_pi):
    .venv/bin/python calibrar_roi_web.py
    .venv/bin/python calibrar_roi_web.py --ir-high
    .venv/bin/python calibrar_roi_web.py --sem-vcc-ir --porta 8080
"""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from urllib.parse import urlparse

import cv2
import numpy as np
from gpiozero import DigitalInputDevice, DigitalOutputDevice
from picamera2 import Picamera2

# ==============================================================================
# PINOS E VALORES INICIAIS
# ==============================================================================
PINO_LED = 26
PINO_VCC_IR = 19
PINO_DO_IR = 13

ROI_NUMERO_INICIAL = [179, 250, 79, 101]
ROI_NAIPE_INICIAL = [179, 352, 82, 86]

LIMIAR_PRESENCA_INICIAL = 60.0
LIMIAR_VERMELHO_INICIAL = 30.0
AREA_MIN = 15.0
LADO = 32


# ==============================================================================
# VISÃO COMPUTACIONAL (IDÊNTICA AO coleta_web.py E scanner_integrado.py)
# ==============================================================================
def orientar(bruto):
    girado = cv2.rotate(bruto, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return cv2.flip(girado, 1)


def limitar_roi(roi: list[int], max_w: int, max_h: int) -> list[int]:
    x, y, w, h = [int(v) for v in roi]
    w = max(12, min(max_w, w))
    h = max(12, min(max_h, h))
    x = max(0, min(max_w - w, x))
    y = max(0, min(max_h - h, y))
    return [x, y, w, h]


def extrair_simbolo(recorte, limiar_presenca: float, limiar_vermelho: float):
    if recorte is None or recorte.size == 0:
        return None, 0.0, 0.0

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


def montar_previas(res_v, bv, sv, res_n, bn, sn) -> bytes:
    painel = np.full((240, 380, 3), 24, dtype=np.uint8)

    blocos = [
        ("NUMERO (Azul)", res_v, bv, sv, 20, (255, 130, 60)),
        ("NAIPE (Vermelho)", res_n, bn, sn, 200, (80, 80, 255)),
    ]

    for titulo, res, brilho, score_v, ox, cor_borda in blocos:
        cv2.putText(
            painel, titulo, (ox, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.5, cor_borda, 1
        )
        previa = np.zeros((150, 150), dtype=np.uint8)
        if res is not None:
            previa = cv2.resize(res[0], (150, 150), interpolation=cv2.INTER_NEAREST)
        painel[32:182, ox : ox + 150] = cv2.cvtColor(previa, cv2.COLOR_GRAY2BGR)
        cv2.rectangle(painel, (ox, 32), (ox + 150, 182), cor_borda, 2)

        if res is not None:
            cor_txt = "VERMELHO" if res[1] else "PRETO"
            st_cor = (0, 230, 118)
            st_txt = f"OK | {cor_txt}"
        else:
            st_cor = (80, 80, 255)
            st_txt = "SEM SIMBOLO"

        cv2.putText(
            painel, st_txt, (ox, 204), cv2.FONT_HERSHEY_SIMPLEX, 0.48, st_cor, 1
        )
        cv2.putText(
            painel,
            f"Brilho:{brilho:.0f} Verm:{score_v:.0f}",
            (ox, 226),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.44,
            (210, 210, 210),
            1,
        )

    ok, buf = cv2.imencode(".jpg", painel, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    return buf.tobytes() if ok else b""


# ==============================================================================
# INTERFACE WEB
# ==============================================================================
PAGINA_HTML = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="utf-8">
  <title>PokerTable - Calibrador de ROI</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0; padding: 16px;
      background: #121212; color: #f0f0f0;
      font-family: system-ui, sans-serif;
    }
    .layout {
      display: flex; flex-wrap: wrap; gap: 18px;
      max-width: 1120px; margin: 0 auto; align-items: flex-start;
    }
    .cam-wrap {
      position: relative; display: inline-block;
      border: 2px solid #333; border-radius: 8px;
      overflow: hidden; background: #000; user-select: none;
    }
    .cam-wrap img {
      display: block; max-width: 480px; width: 100%; height: auto;
      pointer-events: none;
    }
    .cam-wrap canvas {
      position: absolute; inset: 0; width: 100%; height: 100%;
      cursor: crosshair;
    }
    .painel {
      flex: 1 1 390px; max-width: 460px;
      background: #1d1d1d; padding: 14px;
      border-radius: 8px; border: 1px solid #2e2e2e;
    }
    h2 { margin: 0 0 10px 0; font-size: 18px; }
    h3 { margin: 12px 0 6px 0; font-size: 14px; color: #b0bec5; }
    .row { display: flex; gap: 8px; margin-bottom: 10px; flex-wrap: wrap; }
    button {
      border: none; border-radius: 6px; padding: 8px 11px;
      font-weight: 600; cursor: pointer; color: #fff; background: #37474f;
      font-size: 13px;
    }
    button:hover { filter: brightness(1.12); }
    button.ativo-num { background: #1565c0; outline: 2px solid #90caf9; }
    button.ativo-naipe { background: #c62828; outline: 2px solid #ef9a9a; }
    button.ativo { background: #2e7d32; outline: 2px solid #a5d6a7; }
    .ctrl-grid {
      display: grid; grid-template-columns: 28px 1fr 64px;
      gap: 6px 8px; align-items: center; margin-bottom: 8px;
    }
    .ctrl-grid label { font-size: 13px; font-weight: 600; }
    input[type="range"] { width: 100%; }
    input[type="number"] {
      width: 100%; background: #121212; color: #fff;
      border: 1px solid #444; border-radius: 4px; padding: 4px 6px;
      font-size: 13px;
    }
    .preview-box img {
      width: 100%; border-radius: 6px; border: 1px solid #333; display: block;
    }
    pre {
      background: #111; border: 1px solid #333; border-radius: 6px;
      padding: 10px; font-size: 13px; margin: 6px 0; overflow-x: auto;
      color: #80cbc4;
    }
    .status {
      font-size: 12px; color: #b0bec5; margin-bottom: 8px;
      background: #141414; padding: 8px; border-radius: 6px;
    }
    .dica { font-size: 12px; color: #90a4ae; margin-top: 6px; }
  </style>
</head>
<body>
  <div class="layout">
    <div>
      <div class="cam-wrap" id="cam-wrap">
        <img id="cam-img" src="/stream.mjpg" alt="Câmera" draggable="false">
        <canvas id="overlay"></canvas>
      </div>
      <div class="dica">
        Clique e arraste diretamente na imagem para desenhar a ROI selecionada.
      </div>
    </div>

    <div class="painel">
      <h2>Calibrador de ROI ao Vivo</h2>

      <div class="row">
        <button id="btn-sel-num" class="ativo-num" onclick="selecionarAlvo('roi_num')">
          Editar ROI_NUMERO (Azul)
        </button>
        <button id="btn-sel-naipe" onclick="selecionarAlvo('roi_naipe')">
          Editar ROI_NAIPE (Vermelho)
        </button>
      </div>

      <div class="row">
        <button id="btn-led-auto" onclick="setLed('auto')">LED: Automático (IR)</button>
        <button id="btn-led-on" onclick="setLed('on')">LED: Sempre Ligado</button>
        <button onclick="inverterIR()">Inverter IR</button>
      </div>

      <div id="status-hw" class="status">Conectando...</div>

      <div class="preview-box">
        <img id="preview-img" src="/preview.jpg" alt="Prévias 32x32">
      </div>

      <h3 id="titulo-sliders">Ajuste fino — ROI_NUMERO</h3>
      <div class="ctrl-grid">
        <label>X</label>
        <input id="sl-x" type="range" min="0" max="468" oninput="syncFromSlider('x')">
        <input id="nb-x" type="number" min="0" max="468" oninput="syncFromNumber('x')">

        <label>Y</label>
        <input id="sl-y" type="range" min="0" max="628" oninput="syncFromSlider('y')">
        <input id="nb-y" type="number" min="0" max="628" oninput="syncFromNumber('y')">

        <label>W</label>
        <input id="sl-w" type="range" min="12" max="480" oninput="syncFromSlider('w')">
        <input id="nb-w" type="number" min="12" max="480" oninput="syncFromNumber('w')">

        <label>H</label>
        <input id="sl-h" type="range" min="12" max="640" oninput="syncFromSlider('h')">
        <input id="nb-h" type="number" min="12" max="640" oninput="syncFromNumber('h')">
      </div>

      <h3>Limiares</h3>
      <div class="ctrl-grid">
        <label title="Limiar de brilho">Br.</label>
        <input id="sl-limiar" type="range" min="10" max="200" oninput="syncLimiar(true)">
        <input id="nb-limiar" type="number" min="10" max="200" oninput="syncLimiar(false)">

        <label title="Limiar de vermelho">Vm.</label>
        <input id="sl-verm" type="range" min="5" max="100" oninput="syncVerm(true)">
        <input id="nb-verm" type="number" min="5" max="100" oninput="syncVerm(false)">
      </div>

      <h3>Valores para colar nos scripts</h3>
      <pre id="codigo-saida"></pre>
      <div class="row">
        <button class="ativo" onclick="copiarCodigo()">Copiar coordenadas</button>
        <button onclick="resetarPadrao()">Resetar padrão</button>
      </div>
    </div>
  </div>

  <script>
    let alvo = "roi_num";
    let cfg = {
      frame_w: 480,
      frame_h: 640,
      roi_num: [179, 250, 79, 101],
      roi_naipe: [179, 352, 82, 86],
      limiar: 60,
      limiar_vermelho: 30,
      modo_led: "auto",
    };

    const canvas = document.getElementById("overlay");
    const ctx = canvas.getContext("2d");
    let arrastando = false;
    let p0 = null;
    let p1 = null;
    let timerEnvio = null;

    function atualizarTextoCodigo() {
      const [nx, ny, nw, nh] = cfg.roi_num;
      const [sx, sy, sw, sh] = cfg.roi_naipe;
      document.getElementById("codigo-saida").textContent =
        `ROI_NUMERO = (${nx}, ${ny}, ${nw}, ${nh})\n` +
        `ROI_NAIPE = (${sx}, ${sy}, ${sw}, ${sh})\n` +
        `LIMIAR_PRESENCA = ${Number(cfg.limiar).toFixed(1)}\n` +
        `LIMIAR_VERMELHO = ${Number(cfg.limiar_vermelho).toFixed(1)}`;
    }

    function preencherControles() {
      const [x, y, w, h] = cfg[alvo];
      document.getElementById("sl-x").max = cfg.frame_w - 12;
      document.getElementById("nb-x").max = cfg.frame_w - 12;
      document.getElementById("sl-y").max = cfg.frame_h - 12;
      document.getElementById("nb-y").max = cfg.frame_h - 12;
      document.getElementById("sl-w").max = cfg.frame_w;
      document.getElementById("nb-w").max = cfg.frame_w;
      document.getElementById("sl-h").max = cfg.frame_h;
      document.getElementById("nb-h").max = cfg.frame_h;

      document.getElementById("sl-x").value = x;
      document.getElementById("nb-x").value = x;
      document.getElementById("sl-y").value = y;
      document.getElementById("nb-y").value = y;
      document.getElementById("sl-w").value = w;
      document.getElementById("nb-w").value = w;
      document.getElementById("sl-h").value = h;
      document.getElementById("nb-h").value = h;

      document.getElementById("sl-limiar").value = cfg.limiar;
      document.getElementById("nb-limiar").value = cfg.limiar;
      document.getElementById("sl-verm").value = cfg.limiar_vermelho;
      document.getElementById("nb-verm").value = cfg.limiar_vermelho;

      document.getElementById("titulo-sliders").textContent =
        alvo === "roi_num" ? "Ajuste fino — ROI_NUMERO (Azul)" : "Ajuste fino — ROI_NAIPE (Vermelho)";
      document.getElementById("btn-sel-num").className = alvo === "roi_num" ? "ativo-num" : "";
      document.getElementById("btn-sel-naipe").className = alvo === "roi_naipe" ? "ativo-naipe" : "";
      document.getElementById("btn-led-auto").className = cfg.modo_led === "auto" ? "ativo" : "";
      document.getElementById("btn-led-on").className = cfg.modo_led === "on" ? "ativo" : "";
      atualizarTextoCodigo();
    }

    function enviarConfig(extra = {}) {
      clearTimeout(timerEnvio);
      timerEnvio = setTimeout(async () => {
        const body = {
          roi_num: cfg.roi_num,
          roi_naipe: cfg.roi_naipe,
          limiar: cfg.limiar,
          limiar_vermelho: cfg.limiar_vermelho,
          modo_led: cfg.modo_led,
          ...extra,
        };
        const res = await fetch("/api/config", {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify(body),
        });
        const novo = await res.json();
        cfg.roi_num = novo.roi_num;
        cfg.roi_naipe = novo.roi_naipe;
        atualizarTextoCodigo();
      }, 25);
    }

    function selecionarAlvo(qual) {
      alvo = qual;
      preencherControles();
    }

    function lerCamposRoi(deSlider) {
      const p = deSlider ? "sl" : "nb";
      const x = parseInt(document.getElementById(`${p}-x`).value || "0", 10);
      const y = parseInt(document.getElementById(`${p}-y`).value || "0", 10);
      const w = parseInt(document.getElementById(`${p}-w`).value || "12", 10);
      const h = parseInt(document.getElementById(`${p}-h`).value || "12", 10);
      cfg[alvo] = [x, y, w, h];
      preencherControles();
      enviarConfig();
    }

    function syncFromSlider() { lerCamposRoi(true); }
    function syncFromNumber() { lerCamposRoi(false); }

    function syncLimiar(deSlider) {
      const v = parseFloat(document.getElementById(deSlider ? "sl-limiar" : "nb-limiar").value || "60");
      cfg.limiar = v;
      document.getElementById("sl-limiar").value = v;
      document.getElementById("nb-limiar").value = v;
      atualizarTextoCodigo();
      enviarConfig();
    }

    function syncVerm(deSlider) {
      const v = parseFloat(document.getElementById(deSlider ? "sl-verm" : "nb-verm").value || "30");
      cfg.limiar_vermelho = v;
      document.getElementById("sl-verm").value = v;
      document.getElementById("nb-verm").value = v;
      atualizarTextoCodigo();
      enviarConfig();
    }

    function setLed(modo) {
      cfg.modo_led = modo;
      preencherControles();
      enviarConfig();
    }

    function inverterIR() {
      enviarConfig({inverter_ir: true});
    }

    function resetarPadrao() {
      cfg.roi_num = [179, 250, 79, 101];
      cfg.roi_naipe = [179, 352, 82, 86];
      cfg.limiar = 60;
      cfg.limiar_vermelho = 30;
      preencherControles();
      enviarConfig();
    }

    function copiarCodigo() {
      const txt = document.getElementById("codigo-saida").textContent;
      navigator.clipboard?.writeText(txt);
    }

    // Desenho direto com mouse sobre a imagem
    function pontoNoFrame(evt) {
      const rect = canvas.getBoundingClientRect();
      const rx = Math.max(0, Math.min(rect.width, evt.clientX - rect.left));
      const ry = Math.max(0, Math.min(rect.height, evt.clientY - rect.top));
      return {
        cx: rx,
        cy: ry,
        fx: Math.round((rx / rect.width) * cfg.frame_w),
        fy: Math.round((ry / rect.height) * cfg.frame_h),
      };
    }

    function desenharSelecao() {
      canvas.width = canvas.clientWidth;
      canvas.height = canvas.clientHeight;
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      if (!arrastando || !p0 || !p1) return;
      ctx.strokeStyle = alvo === "roi_num" ? "#42a5f5" : "#ef5350";
      ctx.lineWidth = 2;
      ctx.setLineDash([5, 4]);
      ctx.strokeRect(
        Math.min(p0.cx, p1.cx),
        Math.min(p0.cy, p1.cy),
        Math.abs(p1.cx - p0.cx),
        Math.abs(p1.cy - p0.cy)
      );
    }

    canvas.addEventListener("mousedown", (e) => {
      arrastando = true;
      p0 = pontoNoFrame(e);
      p1 = p0;
      desenharSelecao();
    });

    window.addEventListener("mousemove", (e) => {
      if (!arrastando) return;
      p1 = pontoNoFrame(e);
      desenharSelecao();
    });

    window.addEventListener("mouseup", () => {
      if (!arrastando || !p0 || !p1) return;
      arrastando = false;
      const x = Math.min(p0.fx, p1.fx);
      const y = Math.min(p0.fy, p1.fy);
      const w = Math.abs(p1.fx - p0.fx);
      const h = Math.abs(p1.fy - p0.fy);
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      if (w >= 12 && h >= 12) {
        cfg[alvo] = [x, y, w, h];
        preencherControles();
        enviarConfig();
      }
    });

    async function carregarInicial() {
      const res = await fetch("/api/status");
      const s = await res.json();
      cfg = {...cfg, ...s};
      preencherControles();
    }

    async function atualizarStatus() {
      try {
        const res = await fetch("/api/status");
        const s = await res.json();
        document.getElementById("status-hw").innerHTML =
          `<b>IR:</b> ${s.carta_presente ? "CARTA DETECTADA" : "VAZIO"} (active_high=${s.ir_high}) | ` +
          `<b>LED:</b> ${s.led_on ? "LIGADO" : "DESLIGADO"} | ` +
          `<b>Frame:</b> ${s.frame_w}x${s.frame_h}`;
      } catch (e) {}
    }

    function atualizarPrevia() {
      document.getElementById("preview-img").src = `/preview.jpg?t=${Date.now()}`;
    }

    carregarInicial();
    setInterval(atualizarStatus, 400);
    setInterval(atualizarPrevia, 220);
  </script>
</body>
</html>
""".encode("utf-8")


class BufferStream:
    def __init__(self):
        self.frame_jpeg: bytes | None = None
        self.preview_jpeg: bytes = b""
        self.rodando = True
        self.cond = threading.Condition()

    def atualizar(self, frame_jpeg: bytes, preview_jpeg: bytes) -> None:
        with self.cond:
            self.frame_jpeg = frame_jpeg
            self.preview_jpeg = preview_jpeg
            self.cond.notify_all()

    def encerrar(self) -> None:
        with self.cond:
            self.rodando = False
            self.cond.notify_all()


class ServidorHTTP(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def criar_handler(buffer_stream: BufferStream, estado: dict, lock: threading.Lock):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _json(self, dados: dict):
            corpo = json.dumps(dados).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(PAGINA_HTML)))
                self.end_headers()
                self.wfile.write(PAGINA_HTML)
                return

            if path == "/api/status":
                with lock:
                    dados = {
                        "frame_w": estado["frame_w"],
                        "frame_h": estado["frame_h"],
                        "roi_num": list(estado["roi_num"]),
                        "roi_naipe": list(estado["roi_naipe"]),
                        "limiar": estado["limiar"],
                        "limiar_vermelho": estado["limiar_vermelho"],
                        "modo_led": estado["modo_led"],
                        "carta_presente": estado["carta_presente"],
                        "led_on": estado["led_on"],
                        "ir_high": estado["ir_high"],
                    }
                self._json(dados)
                return

            if path == "/preview.jpg":
                with buffer_stream.cond:
                    img = buffer_stream.preview_jpeg
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(img)))
                self.end_headers()
                self.wfile.write(img)
                return

            if path == "/stream.mjpg":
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
            if urlparse(self.path).path != "/api/config":
                self.send_error(404)
                return

            tam = int(self.headers.get("Content-Length", "0"))
            bruto = self.rfile.read(tam) if tam > 0 else b"{}"
            try:
                dados = json.loads(bruto.decode("utf-8"))
            except Exception:
                self.send_error(400)
                return

            with lock:
                mw, mh = estado["frame_w"], estado["frame_h"]
                if "roi_num" in dados and len(dados["roi_num"]) == 4:
                    estado["roi_num"] = limitar_roi(dados["roi_num"], mw, mh)
                if "roi_naipe" in dados and len(dados["roi_naipe"]) == 4:
                    estado["roi_naipe"] = limitar_roi(dados["roi_naipe"], mw, mh)
                if "limiar" in dados:
                    estado["limiar"] = max(5.0, min(250.0, float(dados["limiar"])))
                if "limiar_vermelho" in dados:
                    estado["limiar_vermelho"] = max(
                        1.0, min(150.0, float(dados["limiar_vermelho"]))
                    )
                if dados.get("modo_led") in ("auto", "on"):
                    estado["modo_led"] = dados["modo_led"]
                if dados.get("inverter_ir"):
                    estado["inverter_ir_req"] = True

                resp = {
                    "roi_num": list(estado["roi_num"]),
                    "roi_naipe": list(estado["roi_naipe"]),
                }
            self._json(resp)

    return Handler


def main():
    parser = argparse.ArgumentParser(description="Calibrador web de ROIs da câmera.")
    parser.add_argument("--ir-high", action="store_true")
    parser.add_argument("--sem-vcc-ir", action="store_true")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--porta", type=int, default=8080)
    args = parser.parse_args()

    lock = threading.Lock()
    estado = {
        "frame_w": 480,
        "frame_h": 640,
        "roi_num": list(ROI_NUMERO_INICIAL),
        "roi_naipe": list(ROI_NAIPE_INICIAL),
        "limiar": LIMIAR_PRESENCA_INICIAL,
        "limiar_vermelho": LIMIAR_VERMELHO_INICIAL,
        "modo_led": "auto",
        "carta_presente": False,
        "led_on": False,
        "ir_high": args.ir_high,
        "inverter_ir_req": False,
    }

    buffer_stream = BufferStream()
    servidor_http = None
    led = None
    vcc_ir = None
    sensor_ir = None
    cap = None

    try:
        servidor_http = ServidorHTTP(
            (args.host, args.porta), criar_handler(buffer_stream, estado, lock)
        )
        threading.Thread(target=servidor_http.serve_forever, daemon=True).start()
        print(
            f"[OK] Calibrador em http://{args.host}:{args.porta}/ "
            f"(ou http://localhost:{args.porta}/ via túnel SSH)",
            flush=True,
        )

        led = DigitalOutputDevice(PINO_LED, initial_value=False)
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
        print("[OK] Câmera pronta. Ajuste as ROIs pelo navegador (Ctrl+C sai).", flush=True)

        while True:
            with lock:
                pediu_inv = estado["inverter_ir_req"]
                if pediu_inv:
                    estado["inverter_ir_req"] = False
                    estado["ir_high"] = not estado["ir_high"]
                    novo_active = estado["ir_high"]
                modo_led = estado["modo_led"]

            if pediu_inv:
                sensor_ir.close()
                sensor_ir = DigitalInputDevice(
                    PINO_DO_IR, pull_up=None, active_state=novo_active
                )

            carta_presente = sensor_ir.is_active
            if modo_led == "on" or carta_presente:
                led.on()
            else:
                led.off()

            bruto = cap.capture_array("main")
            frame = orientar(bruto)
            fh, fw = frame.shape[:2]

            with lock:
                estado["frame_w"] = fw
                estado["frame_h"] = fh
                estado["carta_presente"] = carta_presente
                estado["led_on"] = led.is_active
                rx, ry, rw, rh = limitar_roi(estado["roi_num"], fw, fh)
                nx, ny, nw, nh = limitar_roi(estado["roi_naipe"], fw, fh)
                limiar = estado["limiar"]
                limiar_v = estado["limiar_vermelho"]

            rec_num = frame[ry : ry + rh, rx : rx + rw]
            rec_nai = frame[ny : ny + nh, nx : nx + nw]

            res_v, bv, sv = extrair_simbolo(rec_num, limiar, limiar_v)
            res_n, bn, sn = extrair_simbolo(rec_nai, limiar, limiar_v)

            tela = frame.copy()
            cv2.rectangle(tela, (rx, ry), (rx + rw, ry + rh), (255, 130, 0), 2)
            cv2.putText(
                tela, "NUM", (rx, max(16, ry - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 130, 0), 2
            )
            cv2.rectangle(tela, (nx, ny), (nx + nw, ny + nh), (0, 0, 255), 2)
            cv2.putText(
                tela, "NAIPE", (nx, max(16, ny - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 255), 2
            )

            ok_jpg, buf_frame = cv2.imencode(
                ".jpg", tela, [int(cv2.IMWRITE_JPEG_QUALITY), 80]
            )
            buf_prev = montar_previas(res_v, bv, sv, res_n, bn, sn)
            if ok_jpg:
                buffer_stream.atualizar(buf_frame.tobytes(), buf_prev)

            time.sleep(0.03)

    except KeyboardInterrupt:
        print("\nEncerrando calibrador...", flush=True)
    finally:
        buffer_stream.encerrar()
        if servidor_http is not None:
            servidor_http.shutdown()
            servidor_http.server_close()
        if cap is not None:
            cap.stop()
            cap.close()
        if led is not None:
            led.off()
            led.close()
        if vcc_ir is not None:
            vcc_ir.off()
            vcc_ir.close()
        if sensor_ir is not None:
            sensor_ir.close()
        print("[OK] Tudo encerrado.", flush=True)


if __name__ == "__main__":
    main()
