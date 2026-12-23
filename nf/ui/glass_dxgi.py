"""Windows desktop duplication with a GPU crop before readback."""

import ctypes as C
from ctypes import wintypes as W
import time
from uuid import UUID


class _OutputDesc(C.Structure):
    _fields_ = [('name', W.WCHAR * 32), ('bounds', W.RECT), ('attached', W.BOOL),
                ('rotation', C.c_uint), ('monitor', W.HMONITOR)]


class _TextureDesc(C.Structure):
    _fields_ = [(name, C.c_uint) for name in (
        'width', 'height', 'levels', 'array', 'format', 'samples', 'quality',
        'usage', 'bind', 'cpu_access', 'misc')]


class _FrameInfo(C.Structure):
    _fields_ = [('present_time', C.c_int64), ('mouse_time', C.c_int64),
                ('frames', C.c_uint), ('coalesced', W.BOOL), ('protected', W.BOOL),
                ('mouse', W.POINT), ('visible', W.BOOL),
                ('metadata_size', C.c_uint), ('pointer_size', C.c_uint)]


class _Box(C.Structure):
    _fields_ = [(name, C.c_uint) for name in ('left', 'top', 'front', 'right', 'bottom', 'back')]


class _Mapped(C.Structure):
    _fields_ = [('data', C.c_void_p), ('row_pitch', C.c_uint), ('depth_pitch', C.c_uint)]


_FACTORY = UUID('770aae78-f26f-4dba-a829-253c83d1b387').bytes_le
_OUTPUT = UUID('00cddea8-939b-4b83-a340-a685226666cc').bytes_le
_TEXTURE = UUID('6f15aaf2-d208-4e89-9ab4-489535d34f9c').bytes_le
_PTR = C.c_void_p
_OUT = C.POINTER(_PTR)
_UINT = C.c_uint
_HR = C.c_long
_DXGI_ERROR_WAIT_TIMEOUT = 0x887A0027


def _method(obj, slot, result, *args):
    address = C.cast(obj, C.POINTER(C.POINTER(_PTR)))[0][slot]
    return C.WINFUNCTYPE(result, _PTR, *args)(address)


def _release(obj):
    if obj:
        _method(obj, 2, W.ULONG)(obj)  # IUnknown::Release


def _check(hr):
    if hr < 0:
        raise OSError(f'DXGI error 0x{hr & 0xffffffff:08x}')


class DesktopCrop:
    """One output session, kept on the capture worker."""

    def __init__(self):
        self._factory_api = C.WinDLL('dxgi').CreateDXGIFactory1
        self._factory_api.argtypes = [C.c_char_p, _OUT]
        self._factory_api.restype = _HR
        self._create_device = C.WinDLL('d3d11').D3D11CreateDevice
        self._create_device.argtypes = [_PTR, _UINT, W.HMODULE, _UINT, _PTR, _UINT,
                                       _UINT, _OUT, C.POINTER(_UINT), _OUT]
        self._create_device.restype = _HR
        self._device = self._context = self._duplication = self._staging = None
        self._bounds = self._crop_size = self._previous = None
        self._owns_frame = False
        self._retry_at = 0.0

    def _open(self, bounds):
        factory = _PTR()
        _check(self._factory_api(_FACTORY, C.byref(factory)))
        try:
            enum_adapter = _method(factory, 12, _HR, _UINT, _OUT)  # IDXGIFactory1::EnumAdapters1
            for index in range(16):
                adapter = _PTR()
                if enum_adapter(factory, index, C.byref(adapter)) < 0:
                    break
                try:
                    if self._find_output(adapter, bounds):
                        return True
                finally:
                    _release(adapter)
        finally:
            _release(factory)
        return False

    def _find_output(self, adapter, bounds):
        enum_output = _method(adapter, 7, _HR, _UINT, _OUT)  # IDXGIAdapter::EnumOutputs
        for index in range(16):
            output, output1 = _PTR(), _PTR()
            if enum_output(adapter, index, C.byref(output)) < 0:
                return False
            try:
                desc = _OutputDesc()
                _check(_method(output, 7, _HR, C.POINTER(_OutputDesc))(output, C.byref(desc)))
                r = desc.bounds
                monitor = (r.left, r.top, r.right, r.bottom)
                if not desc.attached or desc.rotation != 1 or not _contains(monitor, bounds):
                    continue
                _check(_method(output, 0, _HR, C.c_char_p, _OUT)(output, _OUTPUT, C.byref(output1)))
                self._device, self._context, self._duplication = _PTR(), _PTR(), _PTR()
                _check(self._create_device(adapter, 0, None, 0x20, None, 0, 7,
                                           C.byref(self._device), None, C.byref(self._context)))
                duplicate = _method(output1, 22, _HR, _PTR, _OUT)  # IDXGIOutput1::DuplicateOutput
                _check(duplicate(output1, self._device, C.byref(self._duplication)))
                self._bounds = monitor
                return True
            finally:
                _release(output1)
                _release(output)
        return False

    def capture(self, bounds, timeout_ms=0):
        now = time.monotonic()
        if now < self._retry_at:
            return None
        try:
            if self._bounds is None or not _contains(self._bounds, bounds):
                self.close()
                if not self._open(bounds):
                    self._retry_at = now + .25
                    return None
            return self._read(bounds, timeout_ms)
        except OSError:
            self.close()
            self._retry_at = now + 1.0
            return None

    def _read(self, bounds, timeout_ms):
        dupl = self._duplication
        info, resource = _FrameInfo(), _PTR()
        if self._owns_frame:
            self._owns_frame = False
            _check(_method(dupl, 14, _HR)(dupl))  # IDXGIOutputDuplication::ReleaseFrame
        acquire = _method(dupl, 8, _HR, _UINT, C.POINTER(_FrameInfo), _OUT)
        hr = acquire(dupl, timeout_ms, C.byref(info), C.byref(resource))
        cached = self._previous is not None and self._previous[0] == bounds
        if hr & 0xffffffff == _DXGI_ERROR_WAIT_TIMEOUT:
            return self._previous[1] if cached else None
        _check(hr)
        self._owns_frame = True
        texture = _PTR()
        try:
            if not info.present_time and cached:
                return self._previous[1]  # Pointer-only update.
            _check(_method(resource, 0, _HR, C.c_char_p, _OUT)(resource, _TEXTURE, C.byref(texture)))
            data = self._copy_patch(texture, bounds)
            self._previous = bounds, data
            return data
        finally:
            _release(texture)
            _release(resource)

    def _copy_patch(self, texture, bounds):
        left, top, right, bottom = bounds
        width, height = right - left, bottom - top
        if self._crop_size is None or width > self._crop_size[0] or height > self._crop_size[1]:
            _release(self._staging)
            self._staging = _PTR()
            # BGRA8, staging usage, CPU read access. DuplicateOutput provides BGRA8.
            capacity = ((width + 63) // 64 * 64, (height + 31) // 32 * 32)
            desc = _TextureDesc(*capacity, 1, 1, 87, 1, 0, 3, 0, 0x20000, 0)
            create = _method(self._device, 5, _HR, C.POINTER(_TextureDesc), _PTR, _OUT)
            _check(create(self._device, C.byref(desc), None, C.byref(self._staging)))
            self._crop_size = capacity
        x, y = self._bounds[:2]
        box = _Box(left - x, top - y, 0, right - x, bottom - y, 1)
        ctx, stage = self._context, self._staging
        copy = _method(ctx, 46, None, _PTR, _UINT, _UINT, _UINT, _UINT, _PTR, _UINT, C.POINTER(_Box))
        copy(ctx, stage, 0, 0, 0, 0, texture, 0, C.byref(box))
        mapped = _Mapped()
        map_resource = _method(ctx, 14, _HR, _PTR, _UINT, _UINT, _UINT, C.POINTER(_Mapped))
        _check(map_resource(ctx, stage, 0, 1, 0, C.byref(mapped)))
        try:
            row_bytes = width * 4
            if mapped.row_pitch == row_bytes:
                return C.string_at(mapped.data, row_bytes * height)
            return b''.join(C.string_at(mapped.data + y * mapped.row_pitch, row_bytes)
                            for y in range(height))
        finally:
            _method(ctx, 15, None, _PTR, _UINT)(ctx, stage, 0)

    def close(self):
        if self._owns_frame:
            _method(self._duplication, 14, _HR)(self._duplication)
            self._owns_frame = False
        for obj in (self._staging, self._duplication, self._context, self._device):
            _release(obj)
        self._device = self._context = self._duplication = self._staging = None
        self._bounds = self._crop_size = self._previous = None


def _contains(outer, inner):
    return (outer[0] <= inner[0] < inner[2] <= outer[2]
            and outer[1] <= inner[1] < inner[3] <= outer[3])
