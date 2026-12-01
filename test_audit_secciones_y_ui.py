# -*- coding: utf-8 -*-
"""
AUDITORIA INTEGRAL: FORMATO POR SECCIONES, REGRESION FORMATO COMPLETO, DCL FONDO BLANCO Y TEMA OSCURO/CLARO
"""
import os
import sys
import io
import time
import threading
import functools
import http.server
import socketserver
import zipfile
import xml.etree.ElementTree as ET
from PIL import Image
from playwright.sync_api import sync_playwright

sys.stdout.reconfigure(encoding='utf-8')

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
MATHCAD_DIR = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(MATHCAD_DIR, 'test_outputs', 'audit_secciones')
os.makedirs(OUT_DIR, exist_ok=True)

WS_NS = 'http://schemas.mathsoft.com/worksheet50'
ML_NS = 'http://schemas.mathsoft.com/math50'


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def start_server():
    handler = functools.partial(QuietHandler, directory=REPO_ROOT)
    httpd = socketserver.TCPServer(('127.0.0.1', 0), handler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, port


def read_flowdoc_from_zip(z, pkg_name):
    if pkg_name not in z.namelist():
        return '', ''
    with zipfile.ZipFile(io.BytesIO(z.read(pkg_name))) as xz:
        xaml = xz.read('Xaml/Document.xaml').decode('utf-8')
        root = ET.fromstring(xaml)
        return ''.join(root.itertext()).strip(), xaml


def check_png_white_bg(png_bytes, label=''):
    im = Image.open(io.BytesIO(png_bytes)).convert('RGB')
    w, h = im.size
    corners = [
        im.getpixel((0, 0)),
        im.getpixel((w - 1, 0)),
        im.getpixel((0, h - 1)),
        im.getpixel((w - 1, h - 1)),
    ]
    for c in corners:
        assert c == (255, 255, 255), f'{label}: esquina no es blanco puro {c}'
    pixels = list(im.getdata())
    white_count = sum(1 for p in pixels if p == (255, 255, 255))
    non_white = len(pixels) - white_count
    white_ratio = white_count / len(pixels)
    assert white_ratio > 0.50, f'{label}: proporcion blanca muy baja ({white_ratio:.2%})'
    assert non_white > 100, f'{label}: imagen parece vacia (solo {non_white} pixeles de dibujo)'


def eval_mathml_expr(el, env):
    tag = el.tag.split('}')[-1]
    if tag == 'real':
        return float(el.text)
    if tag == 'id':
        sub_el = None
        for ch in el:
            if ch.tag.split('}')[-1] == 'Span':
                base = (ch.text or '').strip()
                for sc in ch:
                    if sc.tag.split('}')[-1] == 'Subscript':
                        sub_el = (sc.text or '').strip()
                name = f'{base}_{sub_el}' if sub_el else base
                return env[name]
        name = (el.text or '').strip()
        return env[name]
    if tag == 'parens':
        return eval_mathml_expr(el[0], env)
    if tag == 'apply':
        op = el[0].tag.split('}')[-1]
        args = [eval_mathml_expr(c, env) for c in el[1:]]
        if op == 'plus':
            return args[0] + args[1]
        if op == 'minus':
            return -args[0] if len(args) == 1 else (args[0] - args[1])
        if op == 'neg':
            return -args[0]
        if op == 'mult':
            return args[0] * args[1]
        if op == 'div':
            return args[0] / args[1]
        if op == 'pow':
            return args[0] ** args[1]
        raise ValueError(f'Op no soportado: {op}')
    raise ValueError(f'Tag no soportado: {tag}')


def validate_mcdx_xml_structure(path):
    with zipfile.ZipFile(path, 'r') as z:
        root = ET.fromstring(z.read('mathcad/worksheet.xml'))
        rels_root = ET.fromstring(z.read('mathcad/_rels/worksheet.xml.rels'))
        res_root = ET.fromstring(z.read('mathcad/result.xml'))

        rel_map = {r.attrib['Id']: r.attrib['Target'] for r in rels_root}
        res_ids = {r.attrib['result-id'] for r in res_root}

        seen_rids = set()
        for reg in root.iter(f'{{{WS_NS}}}region'):
            rid = reg.attrib.get('region-id')
            assert rid not in seen_rids, f'{path}: region-id duplicado {rid}'
            seen_rids.add(rid)

        for el in root.iter():
            if 'item-idref' in el.attrib:
                ref = el.attrib['item-idref']
                assert ref in rel_map, f'{path}: item-idref {ref} falta en rels'
                tgt = rel_map[ref].lstrip('/')
                assert tgt in z.namelist(), f'{path}: target {tgt} falta en zip'
            if 'resultRef' in el.attrib:
                rr = el.attrib['resultRef']
                assert rr in res_ids, f'{path}: resultRef {rr} falta en result.xml'

        binary_ops = {'mult', 'div', 'pow', 'greaterThan', 'greaterOrEqual'}
        for r in root.iter(f'{{{WS_NS}}}region'):
            rid = r.attrib.get('region-id')
            for app in r.iter(f'{{{ML_NS}}}apply'):
                assert len(app) > 0, f'{path} r{rid}: apply vacio'
                first_tag = app[0].tag.split('}')[-1]
                # En plotEquations, apply puede ser f(x) con 2 ids
                if first_tag == 'id':
                    continue
                nargs = len(app) - 1
                if first_tag in binary_ops:
                    assert nargs == 2, f'{path} r{rid}: {first_tag} tiene {nargs} args'
                elif first_tag == 'minus':
                    assert nargs in (1, 2), f'{path} r{rid}: minus tiene {nargs} args'
                elif first_tag == 'plus':
                    assert nargs >= 2, f'{path} r{rid}: plus tiene {nargs} args'

        import re
        for al in root.iter(f'{{{WS_NS}}}axisLine'):
            ptm = al.attrib.get('positionticmark')
            if ptm is not None:
                assert re.match(r'^-?\d+$', ptm), f'{path}: positionticmark={ptm} no es entero'


def configure_beam(page, spans, supports, dist_loads, point_loads, applied_moments):
    page.evaluate(
        """(cfg) => {
            state.numSpans = cfg.spans.length;
            state.spans = [...cfg.spans];
            state.supports = {};
            for (const [k, v] of Object.entries(cfg.supports)) {
                state.supports[Number(k)] = v;
            }
            state.distLoads = {};
            for (let i = 0; i < 10; i++) state.distLoads[i] = cfg.distLoads[i] || 0;
            state.pointLoads = {};
            for (let i = 0; i <= 10; i++) state.pointLoads[i] = cfg.pointLoads[i] || 0;
            state.appliedMoments = {};
            for (let i = 0; i <= 10; i++) state.appliedMoments[i] = cfg.appliedMoments[i] || 0;
            buildSpanButtons();
            renderAllInputs();
            calculateAndRender();
        }""",
        {
            'spans': spans,
            'supports': {str(k): v for k, v in supports.items()},
            'distLoads': {str(k): v for k, v in dist_loads.items()},
            'pointLoads': {str(k): v for k, v in point_loads.items()},
            'appliedMoments': {str(k): v for k, v in applied_moments.items()},
        },
    )


def audit_secciones_mcdx(page, path, expected_spans, expected_Ay, expected_By, check_fixed=False):
    validate_mcdx_xml_structure(path)
    N = len(expected_spans)
    coords = [0.0]
    for s in expected_spans:
        coords.append(coords[-1] + s)

    with zipfile.ZipFile(path, 'r') as z:
        ws = z.read('mathcad/worksheet.xml').decode('utf-8')
        root = ET.fromstring(ws)

        # 1. Titulo y encabezados de plantilla
        t0, x0 = read_flowdoc_from_zip(z, 'mathcad/xaml/FlowDocument0.XamlPackage')
        assert 'ULIANOV SABATH CUBA VALENCIA' in t0 and '#FFFFF200' in x0, f'Titulo invalido: {t0}'
        for fd, expected_txt in [
            ('mathcad/xaml/FlowDocument2.XamlPackage', '01. DIAGRAMA DE CUERPO LIBRE DCL'),
            ('mathcad/xaml/FlowDocument5.XamlPackage', '02. CALCULO DE REACCIONES'),
            ('mathcad/xaml/FlowDocument11.XamlPackage', '03. GRAFICAS DE CORTANTE Y MOMENTO'),
        ]:
            txt, xaml = read_flowdoc_from_zip(z, fd)
            assert expected_txt in txt and '#FF31ADC2' in xaml, f'Encabezado invalido {fd}: {txt}'

        # 2. Todas las imagenes en fondo blanco puro
        imgs = [n for n in z.namelist() if n.startswith('mathcad/media/') and n.endswith('.png')]
        assert len(imgs) >= 2 + N, f'Faltan imagenes de cortes: {imgs}'
        for im_name in imgs:
            check_png_white_bg(z.read(im_name), f'{os.path.basename(path)}/{im_name}')

        # 3. Banners de cortes CORTE 1-1 .. CORTE N-N
        for k in range(1, N + 1):
            txt, xaml = read_flowdoc_from_zip(z, f'mathcad/xaml/FlowDocumentCut{k}.XamlPackage')
            assert f'CORTE {k}-{k}' in txt and '#FFFFF200' in xaml, f'Banner corte {k} invalido: {txt}'

        # 4. Reacciones Ay, By (o Ma)
        math_regions = []
        plot_regions = []
        for r in root.iter(f'{{{WS_NS}}}region'):
            for ch in r:
                t = ch.tag.split('}')[-1]
                if t == 'math':
                    math_regions.append(r)
                elif t == 'plot':
                    plot_regions.append(r)

        def find_define_sym(var_prefix, sub=None):
            for r in math_regions:
                df = r.find(f'.//{{{ML_NS}}}define')
                if df is None:
                    continue
                lhs = df[0]
                lhs_tag = lhs.tag.split('}')[-1]
                if lhs_tag == 'id':
                    txt = ''.join(lhs.itertext()).strip()
                    target = f'{var_prefix}{sub}' if sub is not None else var_prefix
                    if txt == target:
                        return r
            return None

        r_ay = find_define_sym('A', 'y')
        assert r_ay is not None, 'Falta definicion Ay'
        ay_val = float(r_ay.find(f'.//{{{ML_NS}}}symResult/{{{ML_NS}}}real').text)
        assert abs(ay_val - expected_Ay) < 0.1, f'Ay={ay_val} != {expected_Ay}'

        if not check_fixed:
            r_by = find_define_sym('B', 'y')
            assert r_by is not None, 'Falta definicion By'
            by_val = float(r_by.find(f'.//{{{ML_NS}}}symResult/{{{ML_NS}}}real').text)
            assert abs(by_val - expected_By) < 0.1, f'By={by_val} != {expected_By}'
        else:
            r_ma = find_define_sym('M', 'a')
            assert r_ma is not None, 'Falta definicion Ma'
            ma_val = float(r_ma.find(f'.//{{{ML_NS}}}symResult/{{{ML_NS}}}real').text)
            assert abs(ma_val - expected_By) < 0.1, f'Ma={ma_val} != {expected_By}'

        # 5. Validar cada V_k(x_k) y M_k(x_k) contra evaluateSectionForces(x)
        def find_fn(fn_name, k):
            for r in math_regions:
                fn = r.find(f'.//{{{ML_NS}}}define/{{{ML_NS}}}function')
                if fn is not None:
                    txt = ''.join(fn[0].itertext()).strip()
                    if txt == f'{fn_name}{k}':
                        return r
            return None

        for k in range(1, N + 1):
            rV = find_fn('V', k)
            rM = find_fn('M', k)
            assert rV is not None and rM is not None, f'Falta V{k} o M{k}'
            symV = rV.find(f'.//{{{ML_NS}}}symResult')[0]
            symM = rM.find(f'.//{{{ML_NS}}}symResult')[0]

            x0_tr = coords[k - 1]
            x1_tr = coords[k]
            for s in range(1, 20):
                xv = x0_tr + (x1_tr - x0_tr) * (s / 20.0)
                v_poly = eval_mathml_expr(symV, {f'x_{k}': xv})
                m_poly = eval_mathml_expr(symM, {f'x_{k}': xv})
                ref = page.evaluate('(x) => evaluateSectionForces(x)', xv)
                assert abs(v_poly - ref['Q']) < 1e-3, f'Tramo {k} x={xv:.3f}: V_poly={v_poly} != Q={ref["Q"]}'
                if not check_fixed:
                    assert abs(m_poly - ref['M']) < 1e-3, f'Tramo {k} x={xv:.3f}: M_poly={m_poly} != M={ref["M"]}'

        # 6. Validar N rangos x_1..x_N y 2 plots multipista con N trazas
        for k in range(1, N + 1):
            rx = find_define_sym('x', k)
            assert rx is not None, f'Falta rango x_{k}'

        assert len(plot_regions) == 2, f'Se esperaban 2 plots, hay {len(plot_regions)}'
        for p_reg in plot_regions:
            traces = p_reg.findall(f'.//{{{WS_NS}}}trace')
            assert len(traces) == N, f'Plot tiene {len(traces)} trazas, se esperaban {N}'


def main():
    httpd, port = start_server()
    url = f'http://127.0.0.1:{port}/index.html'
    console_errors = []
    downloaded_files = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={'width': 1440, 'height': 960}, accept_downloads=True)
            page = context.new_page()
            page.on('pageerror', lambda err: console_errors.append(f'PAGEERROR: {err}'))
            page.on('console', lambda msg: console_errors.append(f'CONSOLE_ERR: {msg.text}') if msg.type == 'error' else None)

            page.goto(url, wait_until='networkidle')
            page.wait_for_selector('#btnDownloadUlianov')
            page.wait_for_selector('#btnDownloadUlianovSecciones')
            page.wait_for_selector('#btnToggleTheme')

            # --- PRUEBA 1: Botones dorados lado a lado e icono de luna ---
            b1 = page.locator('#btnDownloadUlianov')
            b2 = page.locator('#btnDownloadUlianovSecciones')
            b_theme = page.locator('#btnToggleTheme')
            assert b1.is_visible() and b2.is_visible() and b_theme.is_visible()
            assert 'Descargar formato por secciones' in b2.inner_text()
            box1 = b1.bounding_box()
            box2 = b2.bounding_box()
            box_t = b_theme.bounding_box()
            assert box2['x'] > box1['x'], f'El boton por secciones debe estar a la derecha del original: {box1} vs {box2}'
            assert box_t['x'] > box2['x'] and box_t['y'] < 120, f'El icono de luna debe estar arriba a la derecha: {box_t}'

            # Captura en modo oscuro + verificar color de fondo oscuro
            bg_dark = page.evaluate('getComputedStyle(document.body).backgroundColor')
            page.screenshot(path=os.path.join(OUT_DIR, 'audit_ui_dark.png'))

            # Alternar a modo claro y verificar cambio + persistencia tras reload
            b_theme.click()
            page.wait_for_timeout(200)
            has_light = page.evaluate("document.body.classList.contains('light-theme')")
            bg_light = page.evaluate('getComputedStyle(document.body).backgroundColor')
            assert has_light, 'No se activo light-theme al pulsar la luna'
            assert bg_dark != bg_light, f'El fondo no cambio al alternar tema: {bg_dark} == {bg_light}'
            page.screenshot(path=os.path.join(OUT_DIR, 'audit_ui_light.png'))

            page.reload(wait_until='networkidle')
            assert page.evaluate("document.body.classList.contains('light-theme')"), 'No persistio light-theme tras reload'

            # Volver a modo oscuro para probar que PNG y MCDX SIEMPRE descargan con fondo blanco
            page.locator('#btnToggleTheme').click()
            page.wait_for_timeout(200)
            assert not page.evaluate("document.body.classList.contains('light-theme')")

            # --- PRUEBA 2: Descarga PNG en modo oscuro -> debe tener fondo BLANCO ---
            with page.expect_download() as dl_info:
                page.locator('button[onclick="downloadCanvasImage()"]').click()
            dl_png = dl_info.value
            png_path = os.path.join(OUT_DIR, 'esquema_desde_modo_oscuro.png')
            dl_png.save_as(png_path)
            with open(png_path, 'rb') as fp:
                check_png_white_bg(fp.read(), 'PNG descargado en modo oscuro')
            print('  [OK] UI botones, tema oscuro/claro persistente, PNG fondo blanco en modo oscuro')

            # --- PRUEBA 3: Regresion Formato Completo (Default 3 tramos) ---
            with page.expect_download() as dl_info:
                b1.click()
            reg_default = os.path.join(OUT_DIR, 'REG_DEFAULT_3TRAMOS.mcdx')
            dl_info.value.save_as(reg_default)
            validate_mcdx_xml_structure(reg_default)
            with zipfile.ZipFile(reg_default, 'r') as z:
                for img in ['mathcad/media/Image2.png', 'mathcad/media/Image3.png', 'mathcad/media/Image12.png']:
                    check_png_white_bg(z.read(img), f'REG_DEFAULT/{img}')
            downloaded_files.append(reg_default)
            print('  [OK] Regresion formato completo (default 3 tramos) con imagenes fondo blanco')

            # --- PRUEBA 4: Golden 1 (Ejercicio 1: 5 tramos) - Ambos formatos ---
            golden1_cfg = dict(
                spans=[3, 4, 2, 4, 4],
                supports={1: 'pin', 4: 'roller'},
                dist_loads={0: 700, 1: 700},
                point_loads={3: 6000, 5: 3000},
                applied_moments={5: 450},
            )
            configure_beam(page, **golden1_cfg)

            with page.expect_download() as dl_info:
                b1.click()
            g1_comp = os.path.join(OUT_DIR, 'GOLDEN1_COMPLETO.mcdx')
            dl_info.value.save_as(g1_comp)
            validate_mcdx_xml_structure(g1_comp)
            downloaded_files.append(g1_comp)

            with page.expect_download() as dl_info:
                b2.click()
            g1_sec = os.path.join(OUT_DIR, 'GOLDEN1_SECCIONES.mcdx')
            dl_info.value.save_as(g1_sec)
            audit_secciones_mcdx(page, g1_sec, golden1_cfg['spans'], 5810.0, 8090.0)
            downloaded_files.append(g1_sec)
            print('  [OK] Golden 1 (Ejercicio 1 - 5 tramos): Ay=5810, By=8090, 5 cortes verificados')

            # --- PRUEBA 5: Golden 2 (Ejercicio 2: SEGUNDO POR TRAMOS) ---
            golden2_cfg = dict(
                spans=[2, 3, 2, 4, 2],
                supports={1: 'pin', 4: 'roller'},
                dist_loads={3: 600, 4: 600},
                point_loads={0: 2600},
                applied_moments={2: 700},
            )
            configure_beam(page, **golden2_cfg)

            with page.expect_download() as dl_info:
                b2.click()
            g2_sec = os.path.join(OUT_DIR, 'GOLDEN2_SECCIONES.mcdx')
            dl_info.value.save_as(g2_sec)
            audit_secciones_mcdx(page, g2_sec, golden2_cfg['spans'], 3500.0, 2700.0)
            downloaded_files.append(g2_sec)
            print('  [OK] Golden 2 (Ejercicio 2 - 5 tramos con momento en nudo 2): Ay=3500, By=2700')

            # --- PRUEBA 6: Caso Default Viga 600 + 1500 por secciones ---
            page.evaluate("loadPreset('viga_600_1500')")
            with page.expect_download() as dl_info:
                b2.click()
            def_sec = os.path.join(OUT_DIR, 'DEFAULT_SECCIONES.mcdx')
            dl_info.value.save_as(def_sec)
            audit_secciones_mcdx(page, def_sec, [7.0, 1.5, 1.5], 2955.0, 2745.0)
            downloaded_files.append(def_sec)
            print('  [OK] Viga Actual (3 tramos) por secciones: Ay=2955, By=2745')

            # --- PRUEBA 7: Caso Cantilever empotrado por secciones ---
            page.evaluate("loadPreset('cantilever')")
            with page.expect_download() as dl_info:
                b2.click()
            cant_sec = os.path.join(OUT_DIR, 'CANTILEVER_SECCIONES.mcdx')
            dl_info.value.save_as(cant_sec)
            audit_secciones_mcdx(page, cant_sec, [2.0, 2.0], 64.0, 184.0, check_fixed=True)
            downloaded_files.append(cant_sec)
            print('  [OK] Cantilever empotrado (2 tramos) por secciones: Ay=64, Ma=184')

            # --- PRUEBA 8: Caso 10 tramos por secciones ---
            page.evaluate("loadPreset('viga10')")
            with page.expect_download() as dl_info:
                b2.click()
            v10_sec = os.path.join(OUT_DIR, 'VIGA10_SECCIONES.mcdx')
            dl_info.value.save_as(v10_sec)
            reac10 = page.evaluate('state.reactions')
            audit_secciones_mcdx(page, v10_sec, [2.0, 1.5, 2.0, 1.5, 2.0, 1.5, 2.0, 1.5, 2.0, 1.5], reac10['VA'], reac10['VD'])
            downloaded_files.append(v10_sec)
            print('  [OK] Viga 10 tramos por secciones verificada al 100%')

            browser.close()

        assert not console_errors, f'Errores JS en consola: {console_errors}'
        print('  [OK] Cero errores en consola JS del navegador')

        # --- PRUEBA 9: Apertura real en PTC Mathcad Prime 11 COM ---
        print('\n--- Verificando apertura real en PTC Mathcad Prime 11 COM ---')
        try:
            import win32com.client
            mc = win32com.client.Dispatch('MathcadPrime.Application')
            mc.Visible = False
            try:
                for fpath in downloaded_files:
                    ws = mc.Open(os.path.abspath(fpath))
                    corrupted = getattr(ws, 'HasCorruptedRegions', False)
                    assert not corrupted, f'Mathcad reporto regiones corruptas en {fpath}'
                    print(f'  [COM OK] {os.path.basename(fpath)} -> HasCorruptedRegions={corrupted}')
                    # Exportar Golden 1 Secciones a PDF para evidencia visual
                    if os.path.basename(fpath) == 'GOLDEN1_SECCIONES.mcdx':
                        pdf_out = os.path.join(OUT_DIR, 'GOLDEN1_SECCIONES_MATHCAD.pdf')
                        try:
                            ws.SaveAs(os.path.abspath(pdf_out))
                            print(f'  [PDF OK] Exportado {pdf_out}')
                        except Exception as pdf_e:
                            print(f'  [INFO] SaveAs PDF no soportado via COM: {pdf_e}')
                    ws.Close(0)
            finally:
                mc.CloseAll(0)
                mc.Quit(0)
        except Exception as com_err:
            raise AssertionError(f'Fallo validacion Mathcad Prime COM: {com_err}')

        print('\n=== TODAS LAS PRUEBAS DE AUDITORIA PASARON AL 100% ===')
    finally:
        httpd.shutdown()


if __name__ == '__main__':
    main()
