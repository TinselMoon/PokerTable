import time
from gpiozero import DigitalOutputDevice, DigitalInputDevice
vcc = DigitalOutputDevice(19, initial_value=True)
ir = DigitalInputDevice(13, pull_up=None, active_state=True)
print("GPIO 19 LIGADO. Monitorando GPIO 13 (Ctrl+C para sair)...")
try:
    while True:
        estado = "HIGH (3.3V)" if ir.value else "LOW (0V)"
        print(f"DO (GPIO 13) = {ir.value} - {estado}   ", end="\r", flush=True)
        time.sleep(0.15)
except KeyboardInterrupt:
    print("\nEncerrado.")
finally:
    vcc.off(); vcc.close(); ir.close()
