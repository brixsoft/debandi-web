from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import cm
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Spacer

from gestion.models import Clientes, General
from gestion.services.comprobante_service import CERO, GRIS, _fecha, _fmt, _cortar, importe_en_letras


def _caja(data, anchos, estilo_extra=(), gris=True, alto=None):
    """Tabla con recuadro (gris como en GeneXus) y sin bordes internos"""
    tabla = Table(data, colWidths=[a * cm for a in anchos], rowHeights=alto, hAlign='LEFT')
    estilo = [
        ('FONT', (0, 0), (-1, -1), 'Helvetica', 8.5),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('BOX', (0, 0), (-1, -1), 1, colors.black),
        ('LEFTPADDING', (0, 0), (-1, -1), 5),
        ('RIGHTPADDING', (0, 0), (-1, -1), 5),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
    ]
    if gris:
        estilo.append(('BACKGROUND', (0, 0), (-1, -1), GRIS))
    tabla.setStyle(TableStyle(estilo + list(estilo_extra)))
    return tabla


class ReciboService:
    """Impresión de un recibo (cobro), basada en el formato GReci de GeneXus.
    Solo lo que está en la base: cabecera, conceptos cancelados, créditos por bonificación
    y totales. Los efectos de cancelación (cheques, transferencias, retenciones, efectivo)
    no se importan, así que no se imprimen."""

    @staticmethod
    def _cabecera(cpb, general):
        g = general
        loc = g.loc_codi if g else None
        try:
            pci = loc.pci_codi.pci_nomb if loc and loc.pci_codi_id else ''
        except Exception:
            pci = ''
        gen_loca = f"{loc.loc_nomb} - {pci}" if loc and pci else (loc.loc_nomb if loc else '')
        razon = ((g.gen_raz or g.gen_nomb) if g else '') or ''

        data = [
            ['RECIBO', '', '', 'N°', f"{cpb.cpb_pref or ''} - {str(cpb.cpb_nume or 0).zfill(8)}".strip(' -')],
            ['Razón Social:', razon, '', 'Fecha:', _fecha(cpb.cpb_fech)],
            ['Domicilio:', (g.gen_dire if g else '') or '', 'Localidad:', gen_loca, ''],
            ['Condición de IVA:', (g.gen_civa if g else '') or '', 'C.U.I.T.:', (g.gen_cuit if g else '') or '',
             f"Ing. Brutos: {(g.gen_ingB if g else '') or ''}"],
        ]
        return _caja(data, [2.9, 5.6, 1.8, 3.5, 4.2], [
            ('FONT', (0, 0), (0, 0), 'Helvetica-Bold', 20),
            ('TOPPADDING', (0, 0), (-1, 0), 6),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 8),
            ('SPAN', (0, 0), (2, 0)),
            ('FONT', (3, 0), (4, 0), 'Helvetica-Bold', 11),
            ('ALIGN', (3, 0), (3, 1), 'RIGHT'),
            ('FONT', (1, 1), (1, 1), 'Helvetica-Bold', 10),
            ('FONT', (3, 1), (3, 1), 'Helvetica-Bold', 8.5),
            ('SPAN', (3, 2), (4, 2)),
        ])

    @staticmethod
    def _cliente(cliente, cli_codi):
        loc = ''
        if cliente and cliente.loc_codi_id:
            try:
                loc = cliente.loc_codi.loc_nomb or ''
            except Exception:
                loc = ''
        data = [
            ['Recibimos de:', _cortar((cliente.cli_nomb if cliente else '') or '', 10, 9.5, True), 'Cta.Cte Nro:', str(cli_codi or '')],
            ['Domicilio:', (cliente.cli_dire if cliente else '') or '', '', ''],
            ['Localidad:', loc, '', ''],
        ]
        return _caja(data, [2.6, 10.4, 2.6, 2.4], [
            ('FONT', (0, 0), (0, -1), 'Helvetica-Bold', 8.5),
            ('FONT', (2, 0), (2, 0), 'Helvetica-Bold', 8.5),
            ('FONT', (1, 0), (1, 0), 'Helvetica-Bold', 9.5),
            ('ALIGN', (2, 0), (2, 0), 'RIGHT'),
        ])

    @staticmethod
    def _seccion(titulo, renglones):
        """Título + tabla Fecha / Comprobante / Importe"""
        data = [[titulo, '', ''], ['Fecha', 'Comprobante', 'Importe']]
        for d in renglones:
            data.append([_fecha(d.dcp_fech), _cortar(d.dcp_nomb or '', 10.5, 8.5), _fmt(d.dcp_tota)])
        n = len(data)
        return _caja(data, [3.0, 11.0, 4.0], [
            ('SPAN', (0, 0), (-1, 0)),
            ('FONT', (0, 0), (-1, 0), 'Helvetica-Bold', 11),
            ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
            ('BACKGROUND', (0, 0), (-1, 1), GRIS),
            ('FONT', (0, 1), (-1, 1), 'Helvetica-Bold', 8.5),
            ('LINEBELOW', (0, 1), (-1, 1), 0.75, colors.black),
            ('BACKGROUND', (0, 2), (-1, n - 1), colors.white),
            ('ALIGN', (2, 1), (2, -1), 'RIGHT'),
            ('ALIGN', (0, 1), (0, -1), 'CENTER'),
        ], gris=False)

    @staticmethod
    def _totales(cpb):
        data = [
            ['Total Facturas', _fmt(cpb.cob_ifac)],
            ['Interés / Descuento', _fmt(cpb.cob_iint)],
            ['Adelantos', _fmt(cpb.cob_iade)],
            ['Adelantos Previos Descontados', _fmt(cpb.cob_icade)],
            ['TOTAL RECIBO', _fmt(cpb.cpb_tota)],
        ]
        return _caja(data, [14.0, 4.0], [
            ('ALIGN', (0, 0), (-1, -1), 'RIGHT'),
            ('FONT', (0, 0), (0, -2), 'Helvetica-Bold', 8.5),
            ('BACKGROUND', (1, 0), (1, -2), colors.white),
            ('LINEABOVE', (0, -1), (-1, -1), 1, colors.black),
            ('FONT', (0, -1), (-1, -1), 'Helvetica-Bold', 13),
            ('TOPPADDING', (0, -1), (-1, -1), 6),
            ('BOTTOMPADDING', (0, -1), (-1, -1), 8),
        ])

    @staticmethod
    def _letras(cpb):
        return _caja([['Total en Letras:', importe_en_letras(cpb.cpb_tota or CERO)]], [3.0, 15.0], [
            ('FONT', (0, 0), (0, 0), 'Helvetica-Bold', 8.5),
        ], gris=False)

    @staticmethod
    def generar_pdf(cpb, general=None):
        """PDF de un recibo (cpb_tipo 'C'). Retorna BytesIO."""
        if cpb.cpb_tipo != 'C':
            raise ValueError('El comprobante no es un recibo')
        if general is None:
            general = General.objects.select_related('loc_codi__pci_codi').first()
        try:
            cliente = cpb.cli_codi
        except Clientes.DoesNotExist:
            cliente = None

        detalles = list(cpb.detalles.all().order_by('dcp_codi'))
        cancelados = [d for d in detalles if not d.dcp_band]
        bonificaciones = [d for d in detalles if d.dcp_band]

        espacio = Spacer(1, 0.3 * cm)
        elementos = [ReciboService._cabecera(cpb, general), espacio,
                     ReciboService._cliente(cliente, cpb.cli_codi_id), espacio,
                     ReciboService._seccion('Conceptos Cancelados', cancelados)]
        if bonificaciones:
            elementos += [espacio, ReciboService._seccion('Crédito por Bonificación', bonificaciones)]
        elementos += [espacio, ReciboService._totales(cpb), espacio, ReciboService._letras(cpb)]

        def pagina(c, doc):
            if cpb.cpb_band:
                c.saveState()
                c.setFont('Helvetica-Bold', 90)
                c.setFillColor(colors.Color(1, 0, 0, alpha=0.18))
                c.translate(A4[0] / 2, A4[1] / 2)
                c.rotate(40)
                c.drawCentredString(0, 0, 'ANULADO')
                c.restoreState()

        output = BytesIO()
        doc = SimpleDocTemplate(
            output, pagesize=A4,
            leftMargin=1.5 * cm, rightMargin=1.5 * cm, topMargin=1.2 * cm, bottomMargin=1.2 * cm,
            title=f"Recibo {cpb.cpb_pref or ''}-{str(cpb.cpb_nume or 0).zfill(8)}",
        )
        doc.build(elementos, onFirstPage=pagina, onLaterPages=pagina)
        output.seek(0)
        return output
