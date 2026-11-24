import base64
import os
import json
import re
from decimal import Decimal
from io import BytesIO

from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import cm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Flowable

from gestion.models import Articulo, Clientes, Comprobante, General, TipoComprobantes
from gestion.services.cuenta_corriente_service import CuentaCorrienteService

CERO = Decimal('0')

# Logo de la empresa en la cabecera, fijo (no se usa General.gen_logo)
LOGO = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'assets', 'logo-def1.png')

# Bloque de ARCA (QR + C.A.E.) en facturas / notas electrónicas. Desactivado por ahora
# hasta validar que el QR esté bien armado; para mostrarlo de nuevo, poner True.
MOSTRAR_ARCA = False

# Valores del combo vta_cvta de GeneXus, como los imprime
CONDICIONES_VENTA = {
    'CDO': 'Contado',
    'CTC': 'Cta Cte',
    'CHQ': 'Cheques',
    'CRA': 'Crédito Anticipado',
}

# Código de condición de IVA que imprime GeneXus antes del nombre ("1 RESP.INSCRIPTO")
CODIGOS_IVA = {'RESP.INSCRIPTO': '1', 'RESP.MONOTRIBUTO': '4'}

# Pie fijo del formato GImpFa3 (comprobantes A)
PIE = (
    "Este comprobante está expresado en: PESOS ARGENTINOS",
    "Importante: Cheques a la orden de Carlos Dante Debandi",
    "EL RECLAMO POR MERCADERÍA DETERIORADA O EN MAL ESTADO SE PODRÁ EFECTUAR DENTRO DE LAS 48 HS DE RECIBIDA LA MISMA",
)

GRIS = colors.HexColor('#C0C0C0')
ALTO = A4[1]


def _fmt(valor):
    """Como GeneXus: sin separador de miles y punto decimal (1234567.5 -> '1234567.50')"""
    return f"{(valor or CERO):.2f}"


def _cant(valor):
    """Cantidad con 3 decimales, como GeneXus (20 -> '20.000')"""
    return f"{(valor or CERO):.3f}"


def _fecha(valor):
    return valor.strftime('%d/%m/%Y') if valor else ''


# ------------------------------------------------------------
# Importe en letras ("Son pesos ...")
# ------------------------------------------------------------

_UNIDADES = ('', 'UN', 'DOS', 'TRES', 'CUATRO', 'CINCO', 'SEIS', 'SIETE', 'OCHO', 'NUEVE',
             'DIEZ', 'ONCE', 'DOCE', 'TRECE', 'CATORCE', 'QUINCE', 'DIECISEIS', 'DIECISIETE',
             'DIECIOCHO', 'DIECINUEVE', 'VEINTE', 'VEINTIUN', 'VEINTIDOS', 'VEINTITRES',
             'VEINTICUATRO', 'VEINTICINCO', 'VEINTISEIS', 'VEINTISIETE', 'VEINTIOCHO', 'VEINTINUEVE')
_DECENAS = ('', '', '', 'TREINTA', 'CUARENTA', 'CINCUENTA', 'SESENTA', 'SETENTA', 'OCHENTA', 'NOVENTA')
_CENTENAS = ('', 'CIENTO', 'DOSCIENTOS', 'TRESCIENTOS', 'CUATROCIENTOS', 'QUINIENTOS',
             'SEISCIENTOS', 'SETECIENTOS', 'OCHOCIENTOS', 'NOVECIENTOS')


def _menor_mil(n):
    if n == 100:
        return 'CIEN'
    c, resto = divmod(n, 100)
    partes = [_CENTENAS[c]] if c else []
    if resto < 30:
        partes.append(_UNIDADES[resto])
    else:
        d, u = divmod(resto, 10)
        partes.append(_DECENAS[d] + (f' Y {_UNIDADES[u]}' if u else ''))
    return ' '.join(p for p in partes if p)


def _entero_en_letras(n):
    if n == 0:
        return 'CERO'
    partes = []
    millones, resto = divmod(n, 1_000_000)
    miles, unidades = divmod(resto, 1000)
    if millones:
        partes.append('UN MILLON' if millones == 1 else f'{_entero_en_letras(millones)} MILLONES')
    if miles:
        partes.append('MIL' if miles == 1 else f'{_menor_mil(miles)} MIL')
    if unidades:
        partes.append(_menor_mil(unidades))
    return ' '.join(partes)


def importe_en_letras(valor):
    """Como GeneXus: 211266 -> 'doscientos once mil doscientos sesenta y seis con 0/100'"""
    valor = abs(valor or CERO).quantize(Decimal('0.01'))
    entero = int(valor)
    centavos = int((valor - entero) * 100)
    return f"{_entero_en_letras(entero).lower()} con {centavos}/100"


# ------------------------------------------------------------
# Dibujo en posiciones fijas (cm desde arriba a la izquierda de la hoja)
# ------------------------------------------------------------

def _y(top_cm):
    """Distancia desde el borde de arriba de la hoja (cm) -> coordenada de reportlab"""
    return ALTO - top_cm * cm


def _txt(c, x, y, texto, tam=8, negrita=False, alinear='izq'):
    """Texto en x / y (cm); y es la línea base"""
    c.setFont('Helvetica-Bold' if negrita else 'Helvetica', tam)
    texto = '' if texto is None else str(texto)
    if alinear == 'der':
        c.drawRightString(x * cm, _y(y), texto)
    elif alinear == 'centro':
        c.drawCentredString(x * cm, _y(y), texto)
    else:
        c.drawString(x * cm, _y(y), texto)


def _caja(c, x1, y1, x2, y2, grosor=1, relleno=None):
    c.setLineWidth(grosor)
    if relleno is not None:
        c.setFillColor(relleno)
    c.rect(x1 * cm, _y(y2), (x2 - x1) * cm, (y2 - y1) * cm, stroke=1, fill=1 if relleno is not None else 0)
    c.setFillColor(colors.black)


def _linea(c, x1, x2, y, grosor=1):
    c.setLineWidth(grosor)
    c.line(x1 * cm, _y(y), x2 * cm, _y(y))


def _cortar(texto, ancho_cm, tam, negrita=False):
    """Recorta el texto para que entre en una línea (GeneXus corta los textos largos)"""
    fuente = 'Helvetica-Bold' if negrita else 'Helvetica'
    texto = texto or ''
    while texto and stringWidth(texto, fuente, tam) > ancho_cm * cm:
        texto = texto[:-1]
    return texto


class _AlPie(Flowable):
    """Bloque que se dibuja en una posición fija de la hoja (top_cm desde arriba), después de
    los renglones: totales y pie. Ocupa el resto de la hoja; si los renglones ya pasaron esa
    posición, va a la hoja siguiente. dibujar(canvas) usa coordenadas de la hoja."""

    def __init__(self, top_cm, dibujar, margen_izq, margen_inf):
        super().__init__()
        self.top_cm, self.dibujar = top_cm, dibujar
        self.margen_izq, self.margen_inf = margen_izq, margen_inf

    def wrap(self, ancho, alto):
        cursor_cm = (ALTO - self.margen_inf - alto) / cm  # dónde quedaron los renglones
        # 0.3 cm de tolerancia: el área de renglones tiene 6 pt de margen interno
        if cursor_cm <= self.top_cm + 0.3:
            return ancho, alto
        return ancho, alto + 1  # no entra en esta hoja

    def draw(self):
        c = self.canv
        c.saveState()
        c.translate(-self.margen_izq, -self.margen_inf)
        self.dibujar(c)
        c.restoreState()


class ComprobanteService:
    """Impresión de un comprobante de venta, igual (visualmente) a GeneXus:
    - letra A (FACT A, N.CR A, N.DE A): formato GImpFa3
    - letra X / R (REMI X, N.CR X, N.DE X): formato "Presupuesto"
    Las posiciones (cm desde arriba a la izquierda de la hoja) salen de las impresiones de GeneXus."""

    @staticmethod
    def _tipo(cpb):
        try:
            return cpb.com_codi
        except TipoComprobantes.DoesNotExist:
            return None

    @staticmethod
    def _cliente(cpb):
        try:
            return cpb.cli_codi
        except Clientes.DoesNotExist:
            return None

    @staticmethod
    def _datos(cpb, tipo, general, cliente):
        """Textos comunes a los dos formatos"""
        g = general
        loc = g.loc_codi if g else None
        try:
            pci = loc.pci_codi.pci_nomb if loc and loc.pci_codi_id else ''
        except Exception:
            pci = ''
        # Las notas que GeneXus genera desde la cobranza llegan sin cpb_civN: se usa la
        # condición del último comprobante del cliente que la tenga (como el extracto)
        civa = (cpb.cpb_civN or (CuentaCorrienteService.condicion_iva(cliente) if cliente else '')) or ''
        return {
            'gen_raz': (g.gen_raz if g else '') or '',
            'gen_dire': (g.gen_dire if g else '') or '',
            'gen_loca': f"{loc.loc_nomb} - {pci}" if loc and pci else (loc.loc_nomb if loc else ''),
            'gen_tele': (g.gen_tele if g else '') or '',
            'gen_emai': (g.gen_emai if g else '') or '',
            'gen_civa': (g.gen_civa if g else '') or '',
            'gen_cuit': (g.gen_cuit if g else '') or '',
            'gen_ingb': (g.gen_ingB if g else '') or '',
            'gen_inia': g.gen_inia.strftime('%d/%m/%y') if g and g.gen_inia else '',
            'cli_codi': cpb.cli_codi_id,
            'cli_nomb': (cliente.cli_nomb if cliente else '') or '',
            'cli_dire': (cliente.cli_dire if cliente else '') or '',
            'cli_tele': (cliente.cli_tele if cliente else '') or '',
            'cli_cuit': (cliente.cli_cuit if cliente else '') or '',
            'loc_nomb': (cliente.loc_codi.loc_nomb if cliente and cliente.loc_codi_id else '') or '',
            'zon_nomb': ((cliente.zon_codi.zon_nomb or '') if cliente and cliente.zon_codi_id else ''),
            'zon_codi': (cliente.zon_codi_id if cliente and cliente.zon_codi_id else ''),
            'civa': civa,
            'civa_cod': CODIGOS_IVA.get(civa, ''),
            'condicion': CONDICIONES_VENTA.get(cpb.cpb_cvta, cpb.cpb_cvta or ''),
            'vendedor': cpb.vtas_pers or '',
            'numero': str(cpb.cpb_nume or 0).zfill(8),
            'pref': cpb.cpb_pref or '',
            'fecha': _fecha(cpb.cpb_fech),
            'vto': _fecha(cpb.vtas_fven),
            'nped': cpb.vtas_nped or 0,
            'letra': (tipo.com_letr if tipo else '') or '',
            'cod_afip': f"Cod. {tipo.com_afip:02d}" if tipo and tipo.com_afip else '',
            'titulo': (tipo.com_nomb if tipo else cpb.com_codi_id) or '',
        }

    @staticmethod
    def _qr_arca(cpb, tipo, general, cliente):
        """QR de ARCA (RG 4892): https://www.afip.gob.ar/fe/qr/?p=<json en base64>"""
        cuit_emisor = re.sub(r'\D', '', general.gen_cuit if general else '')
        cuit_cliente = re.sub(r'\D', '', (cliente.cli_cuit if cliente else '') or '')
        datos = {
            'ver': 1,
            'fecha': cpb.cpb_fech.strftime('%Y-%m-%d') if cpb.cpb_fech else '',
            'cuit': int(cuit_emisor or 0),
            'ptoVta': int(re.sub(r'\D', '', cpb.cpb_pref or '') or 0),
            'tipoCmp': tipo.com_afip if tipo else 0,
            'nroCmp': cpb.cpb_nume or 0,
            'importe': float(cpb.cpb_tota or 0),
            'moneda': 'PES',
            'ctz': 1,
            'tipoDocRec': 80 if cuit_cliente else 99,
            'nroDocRec': int(cuit_cliente or 0),
            'tipoCodAut': 'E',
            'codAut': int(re.sub(r'\D', '', cpb.vtas_ncae or '') or 0),
        }
        url = 'https://www.afip.gob.ar/fe/qr/?p=' + base64.b64encode(json.dumps(datos).encode()).decode()
        widget = QrCodeWidget(url)
        x1, y1, x2, y2 = widget.getBounds()
        lado = 3.2 * cm
        dibujo = Drawing(lado, lado, transform=[lado / (x2 - x1), 0, 0, lado / (y2 - y1), 0, 0])
        dibujo.add(widget)
        return dibujo

    # ------------------------------------------------------------
    # Formato GImpFa3 (comprobantes A)
    # ------------------------------------------------------------

    @staticmethod
    def _cabecera_a(c, d):
        # logo, letra y datos del comprobante
        try:
            c.drawImage(LOGO, 1.77 * cm, _y(2.75), width=6.4 * cm, height=2.5 * cm,
                        preserveAspectRatio=True, anchor='c', mask='auto')
        except Exception:
            _txt(c, 4.6, 1.8, d['gen_raz'], 14, True, 'centro')
        _txt(c, 10.58, 1.2, d['letra'], 26, True, 'centro')
        _txt(c, 10.6, 1.62, d['cod_afip'], 7.5, True, 'centro')
        _txt(c, 15.2, 1.0, d['titulo'], 14, True, 'centro')
        _txt(c, 13.97, 2.07, 'N°:', 11, True)
        _txt(c, 15.1, 2.07, f"{d['pref']}  -  {d['numero']}", 11, True)
        _txt(c, 14.9, 2.6, 'Fecha:', 9, True)
        _txt(c, 16.3, 2.6, d['fecha'], 9)

        # empresa
        _txt(c, 4.58, 3.5, d['gen_raz'], 8.5, True, 'centro')
        _txt(c, 0.19, 3.95, d['gen_dire'], 8)
        _txt(c, 4.52, 3.95, d['gen_loca'], 8)
        _txt(c, 3.87, 4.38, f"Tel. {d['gen_tele']}", 8)
        _txt(c, 1.9, 4.8, f"Email: {d['gen_emai']}", 8)
        _txt(c, 2.56, 5.25, f"I.V.A. {d['gen_civa']}", 8, True)
        _txt(c, 18.07, 4.38, f"CUIT: {d['gen_cuit']}", 8, True, 'der')
        _txt(c, 18.07, 4.8, f"Ing. Brutos: {d['gen_ingb']}", 8, True, 'der')
        _txt(c, 18.07, 5.25, f"Inicio de Actividad: {d['gen_inia']}", 8, True, 'der')
        _linea(c, 0.19, 20.94, 5.56)

        # cliente
        _txt(c, 2.38, 5.99, 'Razón Social:', 8, True, 'der')
        _txt(c, 2.48, 5.99, _cortar(d['cli_nomb'], 11.5, 8), 8)
        _txt(c, 15.75, 5.99, 'I.V.A.:', 8, True, 'der')
        _txt(c, 15.86, 5.99, d['civa'], 8)
        _txt(c, 2.38, 6.67, 'Domicilio:', 8, True, 'der')
        _txt(c, 2.5, 6.67, _cortar(d['cli_dire'], 6.5, 8), 8)
        _txt(c, 9.2, 6.67, 'Tel:', 8, True)
        _txt(c, 9.95, 6.67, d['cli_tele'], 8)
        _txt(c, 15.75, 6.67, 'IIBB:', 8, True, 'der')
        _txt(c, 2.38, 7.35, 'Localidad:', 8, True, 'der')
        _txt(c, 2.5, 7.35, _cortar(d['loc_nomb'], 4.1, 8), 8)
        _txt(c, 6.73, 7.35, '- Zona:', 8, True)
        _txt(c, 7.88, 7.35, d['zon_nomb'], 8)
        _txt(c, 13.58, 7.35, d['zon_codi'], 8)
        _txt(c, 15.75, 7.35, 'CUIT:', 8, True, 'der')
        _txt(c, 15.83, 7.35, d['cli_cuit'], 8)
        _linea(c, 0.19, 20.94, 7.66)

        # venta
        _txt(c, 0.74, 8.1, d['condicion'], 8)
        _txt(c, 2.26, 8.1, '- Vendedor:', 8, True)
        _txt(c, 3.92, 8.1, d['vendedor'], 8)
        _txt(c, 14.1, 8.1, 'Pedido Nro:', 8, True)
        _txt(c, 17.11, 8.1, d['nped'], 8, False, 'der')
        _txt(c, 17.3, 8.1, '- Vto:', 8, True)
        _txt(c, 18.3, 8.1, d['vto'], 8)

        # títulos de los renglones
        _caja(c, 0.25, 8.45, 20.74, 8.94, 1.5, GRIS)
        for x, t in ((0.74, 'Código'), (2.02, 'Cantidad'), (6.51, 'Descripción'),
                     (14.25, '% Iva'), (16.73, 'P. Unit.'), (19.46, 'Total')):
            _txt(c, x, 8.82, t, 8.5, True)

    @staticmethod
    def _renglones_a(detalles):
        """En los comprobantes A el precio y el total del renglón van sin IVA, como GeneXus
        (en la base están con IVA): importe / (1 + % IVA / 100)"""
        def sin_iva(importe, tiva):
            if importe is None or not tiva:
                return importe
            return (importe / (1 + Decimal(tiva) / 100)).quantize(Decimal('0.01'))

        anchos = [1.55, 1.2, 9.9, 2.25, 2.59, 2.48]
        data = [[str(dt.art_codi or ''), _cant(dt.dcp_cant), _cortar(dt.dcp_nomb, 9.1, 8),
                 f"{(dt.dcp_tiva or CERO):.2f} %", _fmt(sin_iva(dt.dcp_precU, dt.dcp_tiva)),
                 _fmt(sin_iva(dt.dcp_tota, dt.dcp_tiva))] for dt in detalles]
        return ComprobanteService._tabla_renglones(data, anchos, 13, 8, izquierda=(2,), sangria={2: 0.65})

    @staticmethod
    def _pie_a(cpb, tipo, general, cliente):
        total = cpb.cpb_tota or CERO

        def dibujar(c):
            _txt(c, 0.32, 21.95, 'Son pesos', 9)
            _txt(c, 2.27, 21.95, importe_en_letras(total), 6.5)
            _caja(c, 0.35, 22.13, 20.94, 22.62, 1, GRIS)
            for x, t in ((4.06, 'SUB. S/IVA'), (6.5, 'EXENTO'), (9.05, 'SUB. C/IVA'), (11.53, 'NETO'),
                         (14.0, 'IVA 10.5'), (16.2, 'IVA 21'), (19.24, 'TOTAL')):
                _txt(c, x, 22.5, t, 8, True, 'centro')
            for x, v in ((4.82, cpb.vtas_igra), (6.89, cpb.vtas_iexe), (9.87, total),
                         (12.35, cpb.vtas_igra), (14.33, cpb.vtas_iv105), (17.2, cpb.vtas_iv21)):
                _txt(c, x, 23.1, _fmt(v), 10, False, 'der')
            _txt(c, 20.77, 23.15, _fmt(total), 13, True, 'der')
            _linea(c, 0.27, 20.94, 23.35)

            if MOSTRAR_ARCA and cpb.vtas_ncae:
                qr = ComprobanteService._qr_arca(cpb, tipo, general, cliente)
                qr.drawOn(c, 0.27 * cm, _y(26.65))
                _txt(c, 4.3, 25.1, 'Comprobante Autorizado', 8, True)
                _txt(c, 4.3, 25.98, 'C.A.E. N°', 7.5, True)
                _txt(c, 6.16, 25.98, cpb.vtas_ncae, 7.5)
                _txt(c, 4.3, 26.34, 'Vto. C.A.E.:', 7.5, True)
                _txt(c, 6.16, 26.34, _fecha(cpb.vtas_CVto), 7.5)

            _txt(c, 10.5, 26.95, PIE[0], 9, False, 'centro')
            _txt(c, 10.5, 27.45, PIE[1], 10.5, True, 'centro')
            _txt(c, 10.5, 27.9, PIE[2], 7, True, 'centro')
        return dibujar

    # ------------------------------------------------------------
    # Formato "Presupuesto" (comprobantes X / R)
    # ------------------------------------------------------------

    @staticmethod
    def _cabecera_x(c, d, cpb, hoja):
        _txt(c, 0.46, 1.6, d['numero'], 17)
        if (cpb.com_codi_id or '').startswith('N.CR'):
            _txt(c, 8.4, 1.55, '( CREDITO )', 17)
        _txt(c, 13.1, 1.6, 'Hoja:', 6.5, True)
        _txt(c, 14.6, 1.6, hoja, 6.5)
        _caja(c, 15.07, 0.35, 20.3, 1.77, 1)
        _txt(c, 15.9, 1.0, 'Fecha:', 9.5, True)
        _txt(c, 17.2, 1.0, d['fecha'], 9.5)
        _linea(c, 0.35, 20.76, 1.85, 2)

        _txt(c, 0.82, 2.4, 'Cliente:', 8, True)
        _txt(c, 2.18, 2.4, _cortar(d['cli_nomb'], 7.4, 8), 8)
        _txt(c, 9.75, 2.4, 'Cuenta Nro.', 8, True)
        _txt(c, 12.7, 2.4, d['cli_codi'], 8, False, 'der')
        _txt(c, 13.9, 2.4, 'Vendedor:', 8, True)
        _txt(c, 15.6, 2.4, d['vendedor'], 8)

        _txt(c, 0.82, 2.95, 'Domicilio:', 8, True)
        _txt(c, 3.0, 2.95, _cortar(d['cli_dire'], 5.0, 8), 8)
        _txt(c, 8.17, 2.95, _cortar(d['loc_nomb'], 5.8, 8), 8)
        _txt(c, 14.2, 2.95, f"Zona: {d['zon_nomb']}", 8, True)
        _txt(c, 19.07, 2.95, d['zon_codi'], 7)

        _txt(c, 0.82, 3.5, 'Cond. IVA:', 8, True)
        _txt(c, 3.08, 3.5, d['civa_cod'], 8)
        _txt(c, 3.5, 3.5, d['civa'], 8)
        _txt(c, 8.6, 3.5, 'CUIT', 8, True)
        _txt(c, 9.45, 3.5, d['cli_cuit'], 8)
        _txt(c, 11.9, 3.5, 'Ing. Brutos:', 8, True)

        _txt(c, 0.82, 4.0, 'Contacto:', 8)
        _txt(c, 5.9, 4.0, 'Teléfono:', 8)
        _txt(c, 7.45, 4.0, d['cli_tele'], 8)
        _txt(c, 10.6, 4.0, 'Cond. Vta', 8, True)
        _txt(c, 12.3, 4.0, d['condicion'], 8)

        _caja(c, 0.33, 4.28, 20.73, 4.8, 1.5, GRIS)
        _txt(c, 0.54, 4.65, 'Código', 8)
        _txt(c, 3.73, 4.65, 'Cant.', 8)
        _txt(c, 4.63, 4.65, 'Descripción', 8)
        _txt(c, 15.29, 4.65, 'P. Unit', 8, False, 'der')
        _txt(c, 17.7, 4.65, 'Pr.Bonif', 8, False, 'der')
        _txt(c, 20.33, 4.65, 'Total', 8, False, 'der')

    @staticmethod
    def _renglones_x(detalles):
        anchos = [1.30, 1.22, 1.05, 9.10, 2.29, 2.41, 2.65]
        # código alternativo del artículo ("DD10634"); art_codi del renglón no tiene relación
        codigos = dict(Articulo.objects.filter(art_codi__in=[dt.art_codi for dt in detalles if dt.art_codi])
                       .values_list('art_codi', 'art_cn'))
        data = []
        for dt in detalles:
            art_cn = codigos.get(dt.art_codi) or ''
            data.append([str(dt.art_codi or ''), art_cn, _cant(dt.dcp_cant),
                         _cortar(dt.dcp_nomb, 8.3, 7.5), _fmt(dt.dcp_precU), _fmt(dt.dcp_boni), _fmt(dt.dcp_tota)])
        return ComprobanteService._tabla_renglones(data, anchos, 12, 7.5, izquierda=(1, 3), sangria={1: 0.07, 3: 0.7})

    @staticmethod
    def _totales_x(cpb, detalles, top):
        """Cuadro Son pesos / SUBTOTAL / BONIF / TOTAL. SUBTOTAL = suma de los renglones;
        BONIF = SUBTOTAL - TOTAL (una nota sin renglones muestra 0.00 y -total).
        Con renglones va más abajo y lleva debajo el recuadro vacío."""
        total = cpb.cpb_tota or CERO
        subtotal = sum((dt.dcp_tota or CERO for dt in detalles), CERO)

        def dibujar(c):
            t = top
            _caja(c, 0.05, t, 20.68, t + 0.54, 1, GRIS)
            _caja(c, 0.05, t + 0.54, 20.68, t + 1.54, 1)
            c.line(12.7 * cm, _y(t + 0.54), 12.7 * cm, _y(t + 1.54))
            c.line(17.4 * cm, _y(t + 0.54), 17.4 * cm, _y(t + 1.54))
            _txt(c, 0.25, t + 0.4, 'Son pesos', 8.5)
            _txt(c, 12.3, t + 0.4, 'SUBTOTAL', 8, False, 'der')
            _txt(c, 12.75, t + 0.4, 'BONIF 0.00% 0.00% 0.00%', 8)
            _txt(c, 19.05, t + 0.4, 'TOTAL', 8, True, 'centro')
            _txt(c, 0.32, t + 0.95, _cortar(importe_en_letras(total), 9.5, 6.5), 6.5)
            _txt(c, 12.34, t + 1.2, _fmt(subtotal), 11, False, 'der')
            _txt(c, 16.99, t + 1.2, _fmt(subtotal - total), 11, False, 'der')
            _txt(c, 20.5, t + 1.22, _fmt(total), 13, True, 'der')
            # recuadro vacío debajo de los totales: solo en remitos (las N.CR X no lo llevan)
            if detalles and not (cpb.com_codi_id or '').startswith('N.CR'):
                _caja(c, 0.35, t + 1.75, 20.05, t + 4.2, 1)
        return dibujar

    # ------------------------------------------------------------
    # Comunes
    # ------------------------------------------------------------

    @staticmethod
    def _tabla_renglones(data, anchos, alto, tam, izquierda=(), sangria=None):
        tabla = Table(data, colWidths=[a * cm for a in anchos], rowHeights=alto, hAlign='LEFT')
        estilo = [
            ('FONT', (0, 0), (-1, -1), 'Helvetica', tam),
            ('ALIGN', (0, 0), (-1, -1), 'RIGHT'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('LEFTPADDING', (0, 0), (-1, -1), 0),
            ('RIGHTPADDING', (0, 0), (-1, -1), 0),
            ('TOPPADDING', (0, 0), (-1, -1), 0),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
        ]
        for col in izquierda:
            estilo.append(('ALIGN', (col, 0), (col, -1), 'LEFT'))
        for col, sang in (sangria or {}).items():
            estilo.append(('LEFTPADDING', (col, 0), (col, -1), sang * cm))
        tabla.setStyle(TableStyle(estilo))
        return tabla

    @staticmethod
    def generar_pdf(cpb, detalles=None, general=None):
        """PDF de un comprobante de venta. Retorna BytesIO.
        detalles/general se pueden pasar ya armados (si no, se leen de la base)."""
        if cpb.cpb_tipo != 'V':
            raise ValueError('Por ahora solo se imprimen comprobantes de venta')

        if detalles is None:
            detalles = list(cpb.detalles.all().order_by('dcp_codi'))
        if general is None:
            general = General.objects.select_related('loc_codi__pci_codi').first()
        tipo = ComprobanteService._tipo(cpb)
        cliente = ComprobanteService._cliente(cpb)
        d = ComprobanteService._datos(cpb, tipo, general, cliente)
        formato_a = d['letra'] not in ('X', 'R', '')

        if formato_a:
            margen_izq, margen_sup, margen_inf = 0.25 * cm, 8.97 * cm, 1.5 * cm
        else:
            margen_izq, margen_sup, margen_inf = 0.33 * cm, 4.82 * cm, 1.0 * cm

        def pagina(c, doc):
            c.saveState()
            if formato_a:
                ComprobanteService._cabecera_a(c, d)
            else:
                ComprobanteService._cabecera_x(c, d, cpb, c.getPageNumber())
            if cpb.cpb_band:
                c.setFont('Helvetica-Bold', 90)
                c.setFillColor(colors.Color(1, 0, 0, alpha=0.18))
                c.translate(A4[0] / 2, A4[1] / 2)
                c.rotate(40)
                c.drawCentredString(0, 0, 'ANULADO')
            c.restoreState()

        output = BytesIO()
        doc = SimpleDocTemplate(
            output, pagesize=A4,
            leftMargin=margen_izq, rightMargin=0.25 * cm, topMargin=margen_sup, bottomMargin=margen_inf,
            title=f"{cpb.com_codi_id} {cpb.cpb_pref or ''}-{str(cpb.cpb_nume or 0).zfill(8)}",
        )
        elementos = []
        if formato_a:
            if detalles:
                elementos.append(ComprobanteService._renglones_a(detalles))
            elementos.append(_AlPie(21.6, ComprobanteService._pie_a(cpb, tipo, general, cliente),
                                    margen_izq, margen_inf))
        else:
            # con renglones el cuadro de totales va más abajo; sin renglones, pegado a la cabecera
            top = 18.65 if detalles else 4.99
            if detalles:
                elementos.append(ComprobanteService._renglones_x(detalles))
            elementos.append(_AlPie(top, ComprobanteService._totales_x(cpb, detalles, top),
                                    margen_izq, margen_inf))
        doc.build(elementos, onFirstPage=pagina, onLaterPages=pagina)
        output.seek(0)
        return output
