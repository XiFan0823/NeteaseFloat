"""Reproduce a demoted island with topmost lyrics on the real Windows stack."""
import ctypes
import ctypes.wintypes as wt
import os
from pathlib import Path
import sys
import tempfile
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
tmp = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = tmp.name
os.environ['QT_QPA_PLATFORM'] = 'windows'
from PySide6.QtWidgets import QApplication, QWidget
from PySide6.QtCore import Qt
from nf.config import CONFIG
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine

app = QApplication([])
CONFIG.set('window.always_on_top',True,save=False)
engine = SyncEngine()
engine.poll = lambda:False
overlay = Overlay(engine)
overlay._config_show = True
overlay.show()
overlay._config_show = False
lyric = overlay._ensure_lyric_window()
lyric.set_pair('Window order regression','No focus change')
lyric.show()
normal = QWidget()
normal.resize(300,120)
normal.show()
settings = QWidget()
settings.setWindowFlag(Qt.WindowStaysOnTopHint,True)
settings.setProperty('nf_above_components',True)
settings.resize(300,120)
settings.show()
app.processEvents()
api = ctypes.WinDLL('user32',use_last_error=True)
api.SetWindowPos.argtypes=[wt.HWND,wt.HWND,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_int,wt.UINT]
api.SetWindowPos.restype=wt.BOOL
api.GetWindowLongW.argtypes=[wt.HWND,ctypes.c_int]
api.GetWindowLongW.restype=wt.LONG
api.GetForegroundWindow.restype=wt.HWND
api.GetTopWindow.argtypes=[wt.HWND]
api.GetTopWindow.restype=wt.HWND
api.GetWindow.argtypes=[wt.HWND,wt.UINT]
api.GetWindow.restype=wt.HWND
handles=[int(w.winId()) for w in (overlay,lyric,settings)]
def topmost(h):return bool(api.GetWindowLongW(h,-20)&8)
def order():
    values=[]
    h=api.GetTopWindow(None)
    while h and len(values)<500:
        values.append(h)
        h=api.GetWindow(h,2)
    return values
try:
    api.SetWindowPos(handles[0],wt.HWND(-2),0,0,0,0,0x213)
    normal.raise_()
    assert not topmost(handles[0]) and topmost(handles[1])
    geometry=overlay.geometry()
    foreground=api.GetForegroundWindow()
    overlay._maintain_component_stack(force=True)
    assert all(topmost(h) for h in handles)
    stack=order()
    assert stack.index(handles[2])<stack.index(handles[1])<stack.index(handles[0]), [stack.index(h) for h in handles]
    assert api.GetForegroundWindow()==foreground
    assert overlay.geometry()==geometry
    from nf.ui.window_stack import raise_group
    assert raise_group(overlay) is False, 'correct stack was unnecessarily reordered'
    CONFIG.set('window.always_on_top',False,save=False)
    api.SetWindowPos(handles[0],wt.HWND(-2),0,0,0,0,0x213)
    overlay._maintain_component_stack(force=True)
    assert not topmost(handles[0]), 'disabled always-on-top must remain disabled'
    print('PASS native stack: settings > lyrics > island; repairs lost topmost without focus/position changes; respects disabled setting')
finally:
    overlay.release_resources()
    for w in (settings,normal,lyric,overlay):w.close()
    engine.close()
