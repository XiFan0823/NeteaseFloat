"""Hidden/native raster checks for shared continuous outer corners and borders."""
import importlib.util
import json
import math
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['QT_QPA_PLATFORM'] = 'windows'
temp = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = temp.name
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath
from PySide6.QtWidgets import QApplication, QWidget
from nf.config import CONFIG
from nf.ui import island
from nf.ui.background_contrast import OUTLINE_OPACITY, stroke
from nf.ui.quick_panel import DH, DW, QuickPanel, panel_corner_radius

BACKUP = Path(os.environ.get('NETEASEFLOAT_RENDER_BASELINE',
              str(ROOT / 'backup-continuous-corners-20261109' / 'nf' / 'ui')))


def old_module(name):
    spec = importlib.util.spec_from_file_location('nf.ui._previous_'+name, BACKUP / (name+'.py'))
    mod = importlib.util.module_from_spec(spec)
    # A current baseline island can import shared corner helpers. Bind its
    # matching saved kernel, without changing already-imported current helpers.
    if name == 'island' and (BACKUP / 'continuous_corners.py').is_file():
        kernel = old_module('continuous_corners')
        with patch.dict(sys.modules, {'nf.ui.continuous_corners':kernel}):
            spec.loader.exec_module(mod)
    else:
        spec.loader.exec_module(mod)
    return mod


def canvas(w, h, dpr):
    image = QImage(math.ceil(w*dpr), math.ceil(h*dpr), QImage.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(dpr)
    image.fill(Qt.transparent)
    return image


def render(path, w, h, dpr, border=stroke, state=None):
    image = canvas(w, h, dpr)
    p = QPainter(image)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    p.fillPath(path, Qt.black)
    border(p, path, state or SimpleNamespace(_contrast_alpha=1.), 1.)
    p.end()
    return image


def width_sum(image, x, y, nx, ny):
    """White premultiplied coverage integrated across a normal, in logical px."""
    dpr = image.devicePixelRatioF()
    def sample(px, py):
        px, py = px*dpr-.5, py*dpr-.5
        ix, iy = math.floor(px), math.floor(py)
        fx, fy = px-ix, py-iy
        value = 0.
        for dx, wx in ((0,1-fx),(1,fx)):
            for dy, wy in ((0,1-fy),(1,fy)):
                xx, yy = ix+dx, iy+dy
                if 0 <= xx < image.width() and 0 <= yy < image.height():
                    c = image.pixelColor(xx, yy)
                    value += wx*wy*c.red()*c.alpha()/65025.
        return value
    return sum(sample(x+nx*t/10, y+ny*t/10) for t in range(-25,26)) / 10


def border_stats(path, image, opacity=OUTLINE_OPACITY):
    values = []
    for i in range(1,128):
        t = i/128
        point = path.pointAtPercent(t)
        angle = math.radians(path.angleAtPercent(t))
        values.append(width_sum(image, point.x(), point.y(), math.sin(angle), math.cos(angle))/max(.001,opacity))
    return {'min':round(min(values),4), 'max':round(max(values),4),
            'mean':round(statistics.mean(values),4),
            'rms_from_.9':round(math.sqrt(statistics.mean((v-.9)**2 for v in values)),4)}


def matrix(panel):
    checked = 0
    coverage = []
    panel_deltas=[]
    for dpr in (1.,1.25,1.5,2.):
        for width,height in ((311.,39.),(120.,39.),(2.,39.),(600.,274.)):
            for ratio in (0.,.45,.5):
                path = island.island_capsule_path(width,height,ratio)
                path.translate(8.,8.)
                end = island.transition_path(QRectF(8.,8.,width,height), min(width,height)/2,ratio,1.)
                assert render(path,width+16,height+16,dpr) == render(end,width+16,height+16,dpr)
                bounds = path.boundingRect()
                assert abs(bounds.width()-width)<1e-7 and abs(bounds.height()-height)<1e-7
                if width >= 100 and height <= 40 and ratio == .45:
                    img = render(path,width+16,height+16,dpr)
                    stats = border_stats(path,img)
                    assert stats['min'] > .40, (dpr,width,stats,'outline has a gap')
                    coverage.append({'dpr':dpr,'width':width,**stats})
                checked += 1
        for rscale in (0.,.25,.6,1.,1.4):
            CONFIG.set('window.panel_radius',rscale,save=False)
            for scale in (.219,.35584,.547445):
                panel._k = scale
                w,h=DW*scale,DH*scale
                path = panel._card_path()
                path.translate(8.,8.)
                end = island.transition_path(QRectF(8.,8.,w,h),panel_corner_radius(scale),.45,0.)
                assert render(path,w+16,h+16,dpr) == render(end,w+16,h+16,dpr), (dpr,rscale,scale)
                actual = canvas(w+16,h+16,dpr)
                p=QPainter(actual)
                p.setRenderHint(QPainter.Antialiasing)
                p.setRenderHint(QPainter.SmoothPixmapTransform)
                p.translate(8.,8.)
                panel._paint_card(p)
                p.end()
                expected=render(end,w+16,h+16,dpr)
                if actual != expected:
                    a,b=bytes(actual.constBits()),bytes(expected.constBits())
                    delta=[abs(x-y) for x,y in zip(a,b)]
                    panel_deltas.append({'dpr':dpr,'radius':rscale,'scale':scale,
                                         'max_premultiplied_rgba_delta':max(delta),
                                         'max_alpha_delta':max(delta[3::4])})
                checked+=1
    assert island.island_capsule_path(0.,39.,.45).isEmpty()
    assert island.island_capsule_path(311.,0.,.45).isEmpty()
    print(f'PASS: {checked} static/transition/panel endpoint cases; four DPRs, short 2px capsule, five panel radii')
    print('actual panel vs transition stroke deltas',json.dumps(panel_deltas))
    assert not panel_deltas, 'actual panel differs from its transition endpoint'
    return {'coverage':coverage,'panel_deltas':panel_deltas}


def benchmark(old_island, old_border):
    results=[]
    for dpr in (1.,1.25,2.):
        for model, border, label in ((old_island,old_border,'before'),(island,stroke,'after')):
            costs=[]
            path_cost=[]
            for i in range(40):
                k=i/39
                w,h=311+79*k,39+139*k
                radius=19.5+(70*390/1096-19.5)*k
                start=time.perf_counter()
                path=model.transition_path(QRectF(8,8,w,h),radius,.45,1-k)
                path_cost.append((time.perf_counter()-start)*1000)
                start=time.perf_counter()
                render(path,w+16,h+16,dpr,border)
                costs.append((time.perf_counter()-start)*1000)
            results.append({'dpr':dpr,'version':label,
                'path_median_ms':round(statistics.median(path_cost),3),
                'paint_median_ms':round(statistics.median(costs),3),
                'paint_p95_ms':round(sorted(costs)[int(.95*(len(costs)-1))],3)})
    print('Dynamic path/border benchmarks',json.dumps(results))
    return results


def compare_stroke(old_border, old_opacity):
    comparisons=[]
    for dpr in (1.,1.25,1.5,2.):
        path=island.island_capsule_path(311,39,.45)
        path.translate(8,8)
        for border,label,opacity in ((old_border,'old stroke',old_opacity),(stroke,'new stroke',OUTLINE_OPACITY)):
            img=render(path,327,55,dpr,border)
            comparisons.append({'dpr':dpr,'version':label,'opacity':opacity,**border_stats(path,img,opacity)})
    print('Same analytic path, old/new stroke coverage',json.dumps(comparisons))
    return comparisons


def stroke_benchmark(old_border):
    """Alternate old/new order on exactly the same analytic paths and devices."""
    output=[]
    for dpr,w,h in ((1.,311.,39.),(1.25,311.,39.),(1.25,390.,178.),(2.,390.,178.),(2.,1200.,548.)):
        times={'old':[],'new':[]}
        count=18 if w>1000 else 80
        for i in range(count):
            k=(i%40)/39
            path=island.transition_path(QRectF(8,8,w,h),min(h/2,25+.5*k),.45,k)
            order=((old_border,'old'),(stroke,'new')) if i%2 else ((stroke,'new'),(old_border,'old'))
            for border,label in order:
                start=time.perf_counter()
                render(path,w+16,h+16,dpr,border)
                times[label].append((time.perf_counter()-start)*1000)
        row={'dpr':dpr,'width':w,'height':h,
             'old_median_ms':round(statistics.median(times['old']),3),
             'new_median_ms':round(statistics.median(times['new']),3),
             'old_p95_ms':round(sorted(times['old'])[int(.95*(count-1))],3),
             'new_p95_ms':round(sorted(times['new'])[int(.95*(count-1))],3)}
        output.append(row)
    print('Isolated same-path stroke benchmark',json.dumps(output))
    return output


def preview(old_island, old_border):
    image=QImage(1000,530,QImage.Format_ARGB32_Premultiplied)
    image.fill(QColor('#20242b'))
    p=QPainter(image)
    p.setPen(Qt.white)
    font=QFont('Segoe UI',13)
    p.setFont(font)
    for column,(model,label) in enumerate(((old_island,'BEFORE: flat cap / bright rim'),(island,'AFTER: curved cap / subtle rim'))):
        x=25+column*490
        p.drawText(x,30,label)
        for y,w,h,ratio,title in ((65,311,39,.45,'311 x 39, current curvature .45'),
                                   (175,390,178,.45,'Expanded panel, radius = 1')):
            if y==65:
                path=model.island_capsule_path(w,h,ratio)
            else:
                if hasattr(model,'panel_path'):
                    path=model.panel_path(QRectF(0,0,w,h),70*w/1096)
                else:
                    path=QPainterPath();path.addRoundedRect(QRectF(0,0,w,h),70*w/1096,70*w/1096)
            path.translate(8,8)
            pm=render(path,w+16,h+16,1.,old_border if column==0 else stroke)
            p.drawImage(x,y,pm)
            p.drawText(x,y+h+39,title)
        # Nearest-neighbour enlargement makes any polygon/AA seams visible.
        path=model.island_capsule_path(311,39,.45);path.translate(8,8)
        pm=render(path,327,55,1.25,old_border if column==0 else stroke)
        corner=pm.copy(10,10,50,50)
        p.drawImage(QRectF(x,415,100,100),corner)
        p.drawText(x+115,460,'2x corner detail / 125% DPI')
    p.end()
    target=ROOT/'.devdata'/'continuous-corners-comparison.png'
    target.parent.mkdir(exist_ok=True)
    assert image.save(str(target))
    print('Saved comparison',target)


def main():
    app=QApplication([])
    overlay=QWidget()
    overlay._contrast_alpha=1.
    overlay._suppress_contrast=False
    panel=QuickPanel(overlay)
    assert not overlay.isVisible() and not panel.isVisible()
    try:
        results={'current_outline_opacity':OUTLINE_OPACITY, 'coverage':matrix(panel)}
        if (BACKUP/'island.py').is_file() and (BACKUP/'background_contrast.py').is_file():
            old_island=old_module('island')
            old_contrast=old_module('background_contrast')
            old_border=old_contrast.stroke
            results.update(baseline=str(BACKUP), benchmark=benchmark(old_island,old_border),
                           stroke_comparison=compare_stroke(old_border,getattr(old_contrast,'OUTLINE_OPACITY',1.)),
                           same_path_stroke_benchmark=stroke_benchmark(old_border))
            preview(old_island, old_border)
        else:
            print("Historical comparison skipped: original baseline files not supplied")
        target=ROOT/'.devdata'/'continuous-corners-render-results.json'
        target.parent.mkdir(exist_ok=True)
        target.write_text(json.dumps(results,indent=2),encoding='utf-8')
        assert not overlay.isVisible() and not panel.isVisible()
        print('PASS: all widgets stayed hidden; no player or user settings touched')
    finally:
        panel.close();overlay.close();app.processEvents()


if __name__=='__main__':
    main()
