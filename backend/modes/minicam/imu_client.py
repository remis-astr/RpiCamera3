"""Client WebSocket de l'IMU du MiniCam (BNO085, route /ws/imu de Minicam).

Porté de libastrostack/finder/imu_client.py (Rpicamera2) : cache thread-safe
du dernier quaternion, reconnexion automatique. Sert au réglage en direct de
la mise en station (écart courant à l'orientation cible).
"""
from __future__ import annotations

import json
import logging
import threading
import time

log = logging.getLogger(__name__)

_RECONNECT_DELAY = 3.0   # s entre deux tentatives
_STALE_MS = 5000         # sans message depuis ce délai → considéré déconnecté


class IMUClient:
    def __init__(self, host: str) -> None:
        self.host = host
        self._url = f"ws://{host}/ws/imu"
        self._lock = threading.Lock()
        self._q: list[float] = [1.0, 0.0, 0.0, 0.0]
        # Heure LOCALE de réception (ms) : sur le hotspot terrain sans NTP,
        # l'horloge du MiniCam (champ "t") peut être décalée de la nôtre.
        self._ts: int | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ws = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="imu-client")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def get(self) -> tuple[list[float], int | None]:
        """(q [w,x,y,z], horodatage ms) — horodatage None si rien reçu."""
        with self._lock:
            return list(self._q), self._ts

    @property
    def connected(self) -> bool:
        ts = self._ts
        return ts is not None and (int(time.time() * 1000) - ts) < _STALE_MS

    def _run(self) -> None:
        import websocket   # websocket-client

        while not self._stop.is_set():
            try:
                self._ws = websocket.WebSocketApp(self._url, on_message=self._on_message)
                self._ws.run_forever(ping_interval=10, ping_timeout=5)
            except Exception as exc:
                log.warning("IMU MiniCam : %s", exc)
            self._ws = None
            if not self._stop.is_set():
                self._stop.wait(_RECONNECT_DELAY)

    def _on_message(self, _ws, raw: str) -> None:
        try:
            data = json.loads(raw)
            with self._lock:
                self._q = data["q"]
                self._ts = int(time.time() * 1000)
        except Exception:
            log.debug("Message IMU illisible : %s", raw[:80])
