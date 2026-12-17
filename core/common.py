import logging
import sys
import threading

moji_server = None

_logger_lock = threading.Lock()
_logger_initialized = False


class _SafeStreamHandler(logging.StreamHandler):
    """StreamHandler that never fails on Windows GUI stdout (None or GBK)."""

    def emit(self, record):
        if self.stream is None:
            return
        try:
            super().emit(record)
        except UnicodeEncodeError:
            try:
                msg = self.format(record)
                encoding = getattr(self.stream, "encoding", None) or "utf-8"
                safe_msg = msg.encode(encoding, errors="replace").decode(encoding, errors="replace")
                self.stream.write(safe_msg + self.terminator)
                self.flush()
            except Exception:
                pass
        except Exception:
            pass


def get_logger() -> logging.Logger:
    global _logger_initialized

    logger = logging.getLogger("anki_moji")
    if not _logger_initialized:
        with _logger_lock:
            if not _logger_initialized:
                if sys.stdout is not None:
                    handler = _SafeStreamHandler(stream=sys.stdout)
                    handler.setFormatter(
                        logging.Formatter(fmt="%(asctime)s %(levelname)s %(name)s %(message)s")
                    )
                    logger.addHandler(handler)
                else:
                    logger.addHandler(logging.NullHandler())
                logger.setLevel(logging.INFO)
                logger.propagate = False
                _logger_initialized = True
    return logger
