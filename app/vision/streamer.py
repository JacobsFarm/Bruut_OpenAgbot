import cv2
import numpy as np
import threading
import time
import os
import queue
from datetime import datetime
from ultralytics import YOLO

try:
    import gxipy as gx
except ImportError:
    gx = None

# Maximaal aantal gebufferde frames voor de gx camera.
# Bij 15 fps = max 200ms latency voordat de queue geleegd wordt.
GX_QUEUE_MAX = 3

# Importeer de nieuwe modules
from app.vision.detection_logger import DetectionLogger
from app.vision.weed_tracker import WeedTracker
from app import gps_system

_ROTATIES = {
    0: None,
    90: cv2.ROTATE_90_CLOCKWISE,
    180: cv2.ROTATE_180,
    270: cv2.ROTATE_90_COUNTERCLOCKWISE,
}

class VisionStreamer:
    def __init__(self, config):
        self.config = config
        
        # Bepaal de bron op basis van het config bestand
        self.camera_type = config['vision'].get('camera_type', 'rtsp')
        if self.camera_type == 'rtsp':
            self.stream_source = config['vision']['rtsp_streams'][0]
        elif self.camera_type == 'usb':
            self.stream_source = config['vision']['usb_camera']['index']
        elif self.camera_type == 'gx':
            self.stream_source = None  # gxipy gebruikt eigen device manager
        else:
            raise ValueError(f"Onbekend camera type: {self.camera_type}")

        self.model = YOLO(config['vision']['yolo_model_path'])
        self.conf_threshold = config['vision']['confidence_threshold']

        # Beeldoriëntatie, bijv. 180 als de camera op zijn kop hangt
        rotatie = int(config['vision'].get('rotatie_graden', 0)) % 360
        if rotatie not in _ROTATIES:
            raise ValueError(f"rotatie_graden moet 0, 90, 180 of 270 zijn (was {rotatie})")
        self.rotatie = _ROTATIES[rotatie]
        self.spiegel_horizontaal = config['vision'].get('spiegel_horizontaal', False)
        self.spiegel_verticaal = config['vision'].get('spiegel_verticaal', False)
        # Waar op de grond het midden van het camerabeeld ligt, t.o.v. het
        # voetpunt van antenne GPS1 (vooruit = +, rechts = +). Daarmee krijgt
        # elke onkruidplant zijn eigen positie in plaats van die van de antenne.
        self.camera_vooruit_m = float(config['vision'].get('camera_offset_forward_m', 0.0))
        self.camera_rechts_m = float(config['vision'].get('camera_offset_right_m', 0.0))

        # Initialiseer onze nieuwe scripts
        self.logger = DetectionLogger()
        self.tracker = WeedTracker(config)
        
        self.latest_frame = None
        self.latest_annotated_frame = None
        self.running = False
        self.lock = threading.Lock()
        self.gx_frame_queue = queue.Queue(maxsize=GX_QUEUE_MAX)
        
        # --- NIEUW: Snapshot map aanmaken en timer instellen ---
        self.snapshot_dir = os.path.join("data", "snapshot")
        os.makedirs(self.snapshot_dir, exist_ok=True) # Maakt de map aan als deze niet bestaat
        self.last_snapshot_time = time.time()

    def start(self):
        self.running = True
        threading.Thread(target=self._capture_loop, daemon=True).start()
        threading.Thread(target=self._inference_loop, daemon=True).start()

    def _orienteer(self, frame):
        """Draait/spiegelt het camerabeeld volgens de config, vóór inference en opslag."""
        if self.rotatie is not None:
            frame = cv2.rotate(frame, self.rotatie)
        if self.spiegel_horizontaal and self.spiegel_verticaal:
            frame = cv2.flip(frame, -1)
        elif self.spiegel_horizontaal:
            frame = cv2.flip(frame, 1)
        elif self.spiegel_verticaal:
            frame = cv2.flip(frame, 0)
        return frame

    def _capture_loop(self):
        if self.camera_type == 'gx':
            self._capture_loop_gx()
        else:
            self._capture_loop_cv()

    @staticmethod
    def _maak_gamma_lut(gamma):
        """Software gamma (<1 = lichter, >1 = donkerder). 1.0 = uit."""
        if not gamma or gamma == 1.0:
            return None
        return np.array([255 * (i / 255.0) ** gamma for i in range(256)], dtype=np.uint8)

    def _configureer_gx(self, cam, cfg):
        """Stelt de Daheng camera in vanuit config. Elke optie is optioneel en
        een niet-ondersteunde feature op dit model wordt gelogd, niet fataal."""

        def zet(naam, actie):
            try:
                actie()
            except Exception as e:
                print(f"[VISION] Instelling '{naam}' niet toegepast: {e}")

        auto = {"off": gx.GxAutoEntry.OFF, "once": gx.GxAutoEntry.ONCE,
                "continuous": gx.GxAutoEntry.CONTINUOUS}

        # Belichting
        if cfg.get('exposure_auto', True):
            zet('exposure_auto', lambda: cam.ExposureAuto.set(gx.GxAutoEntry.CONTINUOUS))
            zet('exposure_max_us', lambda: cam.AutoExposureTimeMax.set(cfg.get('exposure_max_us', 500)))
            zet('exposure_min_us', lambda: cam.AutoExposureTimeMin.set(cfg.get('exposure_min_us', 100)))
        else:
            zet('exposure_auto', lambda: cam.ExposureAuto.set(gx.GxAutoEntry.OFF))
            zet('exposure_us', lambda: cam.ExposureTime.set(cfg.get('exposure_us', 600)))

        # Gain
        if cfg.get('gain_auto', True):
            zet('gain_auto', lambda: cam.GainAuto.set(gx.GxAutoEntry.CONTINUOUS))
            zet('gain_max_db', lambda: cam.AutoGainMax.set(cfg.get('gain_max_db', 16)))
            zet('gain_min_db', lambda: cam.AutoGainMin.set(cfg.get('gain_min_db', 0)))
        else:
            zet('gain_auto', lambda: cam.GainAuto.set(gx.GxAutoEntry.OFF))
            zet('gain_db', lambda: cam.Gain.set(cfg.get('gain_db', 8)))

        # Streefhelderheid voor auto-belichting/gain (0-255), hoger = lichter beeld
        if cfg.get('expected_gray') is not None:
            zet('expected_gray', lambda: cam.ExpectedGrayValue.set(cfg['expected_gray']))

        # Hardware gamma en zwartniveau
        if cfg.get('gamma') is not None:
            zet('gamma', lambda: cam.GammaEnable.set(True))
            zet('gamma', lambda: cam.Gamma.set(cfg['gamma']))
        if cfg.get('black_level') is not None:
            zet('black_level', lambda: cam.BlackLevel.set(cfg['black_level']))

        # Witbalans: off / once / continuous
        wb = str(cfg.get('white_balance', 'once')).lower()
        zet('white_balance', lambda: cam.BalanceWhiteAuto.set(auto.get(wb, gx.GxAutoEntry.ONCE)))

        print(f"[VISION] Camera-instellingen toegepast: "
              f"exposure={'auto' if cfg.get('exposure_auto', True) else str(cfg.get('exposure_us', 600)) + 'us'}, "
              f"gain={'auto' if cfg.get('gain_auto', True) else str(cfg.get('gain_db', 8)) + 'dB'}, "
              f"gamma={cfg.get('gamma')}, software_gamma={cfg.get('software_gamma', 1.0)}, "
              f"software_gain={cfg.get('software_gain', 1.0)}, wb={wb}")

    def _capture_loop_gx(self):
        if gx is None:
            print("[VISION] gxipy niet geïnstalleerd. Kan Daheng camera niet starten.")
            return

        cfg = self.config['vision']['gx_camera']
        interval = 1.0 / cfg.get('fps', 15)

        print("[VISION] Verbinden met Daheng (gxipy) camera...")
        device_manager = gx.DeviceManager()
        num, _ = device_manager.update_device_list()
        if num == 0:
            print("[VISION] Geen Daheng camera gevonden. Controleer USB aansluiting.")
            return

        cam = device_manager.open_device_by_index(cfg.get('index', 1))

        self._configureer_gx(cam, cfg)
        gamma_lut = self._maak_gamma_lut(cfg.get('software_gamma', 1.0))
        software_gain = float(cfg.get('software_gain', 1.0))

        cam.stream_on()
        print(f"[VISION] Daheng camera gestart op {cfg.get('fps', 15)} fps.")

        while self.running:
            start = time.time()
            raw = cam.data_stream[0].get_image()
            if raw is None:
                continue

            rgb = raw.convert("RGB")
            img = rgb.get_numpy_array()
            frame = cv2.cvtColor(img, cv2.COLOR_RGB2BGR)
            if software_gain != 1.0:
                frame = cv2.convertScaleAbs(frame, alpha=software_gain)
            if gamma_lut is not None:
                frame = cv2.LUT(frame, gamma_lut)
            frame = self._orienteer(frame)

            # Queue vol = inference kan GPU-piek niet bijhouden: gooi oude frames weg
            # zodat de inference altijd een recente frame krijgt.
            if self.gx_frame_queue.full():
                try:
                    self.gx_frame_queue.get_nowait()
                except queue.Empty:
                    pass
            try:
                self.gx_frame_queue.put_nowait(frame)
            except queue.Full:
                pass

            verstreken = time.time() - start
            wacht = interval - verstreken
            if wacht > 0:
                time.sleep(wacht)

        cam.stream_off()
        cam.close_device()

    def _capture_loop_cv(self):
        print(f"[VISION] Verbinden met camera of video bron: {self.stream_source}")

        os_type = self.config.get('system', {}).get('os', 'linux').lower()

        if self.camera_type == 'usb' and os_type == 'windows':
            print("[VISION] Windows gedetecteerd in config: DirectShow wordt gebruikt.")
            cap = cv2.VideoCapture(self.stream_source, cv2.CAP_DSHOW)
        else:
            cap = cv2.VideoCapture(self.stream_source)

        if self.camera_type == 'usb':
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.config['vision']['usb_camera']['width'])
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.config['vision']['usb_camera']['height'])
            cap.set(cv2.CAP_PROP_FPS, self.config['vision']['usb_camera']['fps'])

            w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            fps = cap.get(cv2.CAP_PROP_FPS)
            print(f"[VISION] USB Camera succesvol geconfigureerd op: {w}x{h} @ {fps} FPS")

        is_video_bestand = False
        if isinstance(self.stream_source, str):
            is_video_bestand = ".mp4" in self.stream_source.lower()

        while self.running:
            ret, frame = cap.read()
            if ret:
                frame = self._orienteer(frame)
                with self.lock:
                    self.latest_frame = frame

                if is_video_bestand:
                    time.sleep(0.033)
            else:
                if is_video_bestand:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                else:
                    time.sleep(0.1)

        cap.release()

    def _inference_loop(self):
        while self.running:
            frame_to_process = None

            if self.camera_type == 'gx':
                try:
                    frame_to_process = self.gx_frame_queue.get(timeout=0.05)
                except queue.Empty:
                    continue
            else:
                with self.lock:
                    # Elk beeld een keer: is de rekenaar sneller dan de
                    # camera, dan telde hetzelfde beeld anders dubbel (en
                    # rekende de GPU voor niets).
                    frame_to_process, self.latest_frame = self.latest_frame, None

            if frame_to_process is not None:
                frame_hoogte, frame_breedte = frame_to_process.shape[:2]
                
                # BELANGRIJK: Gebruik .track() in plaats van () voor tracking ID's
                results = self.model.track(frame_to_process, conf=self.conf_threshold, persist=True, verbose=False)
                
                # Sla de schone frame op (voordat we er blokken op tekenen)
                clean_frame = frame_to_process.copy()
                
                # --- NIEUW: Logica voor de 10-seconden snapshot ---
                current_time = time.time()
                if current_time - self.last_snapshot_time >= 10.0:
                    # Genereer een unieke bestandsnaam met datum en tijd
                    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    snapshot_path = os.path.join(self.snapshot_dir, f"snapshot_{timestamp}.jpg")
                    
                    # Sla de schone (niet geannoteerde) frame op
                    cv2.imwrite(snapshot_path, clean_frame)
                    print(f"[VISION] 10-sec snapshot opgeslagen: {snapshot_path}")
                    
                    # Reset de timer
                    self.last_snapshot_time = current_time

                # Teken de blokken op de nieuwe frame (voor het dashboard en de save)
                annotated_frame = results[0].plot()

                # Planten die in beeld zijn worden getrackt; per plant meerdere screenshots zolang hij in beeld is
                screenshots, afgerond = self.tracker.verwerk_tracks(results[0], frame_breedte, frame_hoogte)

                # Voor elke screenshot-opdracht: vraag GPS en log alles!
                for weed_data in screenshots:
                    # Positie van de plant op de GROND: camerapunt t.o.v.
                    # antenne GPS1 plus de zone in beeld (links/rechts),
                    # gecorrigeerd voor koers, latentie en pitch. Zonder
                    # geldige koers de positie van de robot zelf.
                    punt = gps_system.punt_op_grond(
                        self.camera_vooruit_m, self.camera_rechts_m + weed_data.get("offset_m", 0.0)
                    )
                    if punt is None:
                        pos = gps_system.current_position
                        punt = (pos["lat"], pos["lon"])

                    # Voeg actuele GPS coördinaten toe aan de dataset
                    weed_data["lat"], weed_data["lon"] = punt

                    self.logger.log_screenshot(clean_frame, annotated_frame, weed_data)

                # Planten die uit beeld zijn: detectie afsluiten
                for track_id in afgerond:
                    self.logger.sluit_detectie(track_id)

                with self.lock:
                    self.latest_annotated_frame = annotated_frame
            else:
                time.sleep(0.01)

    def get_mjpeg_stream(self):
        verzonden, moment = None, 0.0
        while self.running:
            with self.lock:
                frame = self.latest_annotated_frame
                
            # Alleen een nieuw beeld coderen en versturen; staat de camera
            # stil, dan eens per seconde hetzelfde (houdt de verbinding open).
            nu = time.monotonic()
            if frame is not None and (frame is not verzonden or nu - moment >= 1.0):
                verzonden, moment = frame, nu
                ret, buffer = cv2.imencode('.jpg', frame)
                if ret:
                    yield (b'--frame\r\n'
                           b'Content-Type: image/jpeg\r\n\r\n' + buffer.tobytes() + b'\r\n')
            time.sleep(0.05)
