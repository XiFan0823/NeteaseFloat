"""Serialize Qt image codec access shared by painting and palette workers.

With this PySide/Qt build, simultaneous QImageReader.size/read calls can
deadlock: the GUI holds the GIL waiting for a codec mutex, while the worker
inside read waits to regain the GIL. A Python lock releases the GIL while
waiting, and keeps the native codec calls from overlapping in the first place.
Pixel analysis and all other painting remain outside this short critical section.
"""
import threading

from PySide6.QtCore import QBuffer, QIODevice, QSize, Qt
from PySide6.QtGui import QImage, QImageReader

_decode_lock = threading.Lock()


def decode_image(data: bytes, max_side: int = 512, square: bool = False) -> QImage:
    if not data:
        return QImage()
    with _decode_lock:
        buffer = QBuffer()
        buffer.setData(data)
        buffer.open(QIODevice.ReadOnly)
        reader = QImageReader(buffer)
        try:
            if square:
                reader.setScaledSize(QSize(max_side, max_side))
            else:
                size = reader.size()
                if size.width() > max_side or size.height() > max_side:
                    reader.setScaledSize(size.scaled(QSize(max_side, max_side), Qt.KeepAspectRatio))
            return reader.read()
        finally:
            # Codec destruction belongs to the critical section too.
            reader.setDevice(None)
            del reader
            buffer.close()
