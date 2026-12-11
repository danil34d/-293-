"""Read one displayed archive frame. Keep the CPU model warm between nearby clicks."""
import base64
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
import threading

READ_TIMEOUT = 90
IDLE_TIMEOUT = 180


class FrameOcrBusy(Exception):
    pass


class FrameOcrUnavailable(Exception):
    pass


def plate_crop(bgr, box):
    import cv2
    if box is None or len(box) < 4:
        return None
    height, width = bgr.shape[:2]
    x1, y1, x2, y2 = map(int, box[:4])
    if x2 <= x1 or y2 <= y1:
        return None
    margin = max(3, round((y2 - y1) * .15))
    crop = bgr[max(0, y1-margin):min(height, max(0, y2+margin)),
               max(0, x1-margin):min(width, max(0, x2+margin))]
    if not crop.size:
        return None
    height, width = crop.shape[:2]
    scale = min(1, 460 / width, 140 / height)
    if scale < 1:
        crop = cv2.resize(crop, (max(1, round(width*scale)), max(1, round(height*scale))),
                          interpolation=cv2.INTER_AREA)
    ok, data = cv2.imencode(".png", crop)
    return base64.b64encode(data).decode("ascii") if ok else None


def recognize(pipeline, png):
    import cv2
    import numpy as np
    from ocr_utils import normalize_plate
    image = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("Unreadable PNG")
    result, = pipeline([cv2.cvtColor(image, cv2.COLOR_BGR2RGB)])
    boxes, texts = result[1], result[8]
    candidates = []
    seen = set()
    for i, raw in enumerate(texts):
        text = normalize_plate(raw)
        if not 2 <= len(text) <= 12 or text in seen:
            continue
        seen.add(text)
        candidates.append({"text": text, "crop_png": plate_crop(image, boxes[i]) if i < len(boxes) else None})
    return candidates


def worker_main():
    # The model and its native libraries print progress. Reserve a separate pipe for replies.
    reply = os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    model = None
    for size in sys.stdin.buffer:
        png = sys.stdin.buffer.read(int(size))
        if len(png) != int(size):
            break
        try:
            if model is None:
                import cv2
                import torch
                from ocr_session import load_plate_pipeline
                torch.set_num_threads(2)
                cv2.setNumThreads(1)
                model = load_plate_pipeline(image_loader=None)
            result = {"candidates": recognize(model, png)}
        except Exception:
            import traceback
            traceback.print_exc(file=sys.stderr)
            result = {"error": "frame_ocr_failed"}
        reply.write(json.dumps(result).encode("ascii") + b"\n")


class FrameReader:
    """One bounded, on-demand model per dashboard. All calls run off the HTTP event loop."""
    def __init__(self):
        self.lock = threading.Lock()
        self.process = None
        self.timer = None

    def _start(self):
        from win_quiet import quiet_popen
        env = dict(os.environ, CUDA_VISIBLE_DEVICES="-1", OMP_NUM_THREADS="2", MKL_NUM_THREADS="2",
                   OPENBLAS_NUM_THREADS="2", KMP_DUPLICATE_LIB_OK="TRUE", PYTHONIOENCODING="utf-8")
        log_path = Path(__file__).resolve().parent / "логи" / "frame-ocr.log"
        log_path.parent.mkdir(exist_ok=True)
        executable = Path(sys.executable)
        if executable.name.lower() == "pythonw.exe":
            executable = executable.with_name("python.exe")
        with log_path.open("ab") as log:
            return quiet_popen([str(executable), "-u", str(Path(__file__).resolve())], reason="OCR выбранного кадра",
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, env=env)

    def _stop(self):
        proc, self.process = self.process, None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                # A stuck reader may still own a pipe lock. Stop it before closing the pipes.
                import psutil
                try:
                    children = psutil.Process(proc.pid).children(recursive=True)
                    for child in reversed(children):
                        try:
                            child.kill()
                        except psutil.NoSuchProcess:
                            pass
                except psutil.NoSuchProcess:
                    pass
                proc.kill()
                proc.wait(timeout=5)
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            proc.stdout.close()

    def _expire(self, proc, timer):
        with self.lock:
            if self.process is proc and self.timer is timer:
                self._stop()
                self.timer = None

    def close(self):
        with self.lock:
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
            self._stop()

    def read(self, png):
        if not self.lock.acquire(blocking=False):
            raise FrameOcrBusy()
        try:
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
            if self.process is None or self.process.poll() is not None:
                self._stop()
                self.process = self._start()
            proc = self.process
            reply = Queue(maxsize=1)

            def exchange():
                try:
                    proc.stdin.write(str(len(png)).encode("ascii") + b"\n" + png)
                    proc.stdin.flush()
                    reply.put(json.loads(proc.stdout.readline()))
                except (OSError, ValueError) as error:
                    reply.put(error)

            threading.Thread(target=exchange, daemon=True).start()
            try:
                result = reply.get(timeout=READ_TIMEOUT)
            except Empty as error:
                raise FrameOcrUnavailable("Время ожидания OCR истекло.") from error
            if not isinstance(result, dict) or not isinstance(result.get("candidates"), list):
                raise FrameOcrUnavailable("Не удалось прочитать кадр. Повторите попытку.")
            timer = threading.Timer(IDLE_TIMEOUT, lambda: self._expire(proc, timer))
            timer.daemon = True
            self.timer = timer
            timer.start()
            return result["candidates"]
        except (OSError, FrameOcrUnavailable):
            self._stop()
            raise
        finally:
            self.lock.release()


if __name__ == "__main__":
    worker_main()
