"""Read-only, bounded-size PCB image for multimodal MCP clients. Never import a GUI session."""
from math import isfinite
from weaveengine.mcp_inspect30 import _View
from weaveengine.live_canvas30 import pack_base, pack_frame


def picture(checkpoint, *, layer=None, box=None, net=None, pending=True, prior=None):
    from PySide6.QtCore import Qt, QBuffer, QIODevice, QPointF
    from PySide6.QtGui import QImage, QPainter, QPainterPath, QColor, QPen, QPolygonF
    view = _View(checkpoint, layer=layer, net=net)
    if type(pending) is not bool:
        raise ValueError("Use um booleano para pending.")
    b = view.board
    a, c, u, v = b.outline.bounds
    if box is not None:
        if (not isinstance(box,(list,tuple)) or len(box)!=4 or
                not all(type(n) in (int,float) and isfinite(n) for n in box)):
            raise ValueError("Informe quatro coordenadas finitas em mm.")
        x,y,r,t=box
        if r-x < .1 or t-y < .1 or x<a-.001 or y<c-.001 or r>u+.001 or t>v+.001:
            raise ValueError("Selecione uma janela dentro dos limites da placa com ao menos 0,1 mm por lado.")
        a,c,u,v=box
    scale=1256/max(u-a,v-c)
    width,height=[max(56,24+round(d*scale)) for d in (u-a,v-c)]
    image=QImage(width,height,QImage.Format_RGB32)
    image.fill(QColor("#0d1621"))
    paint=QPainter(image)
    paint.setRenderHint(QPainter.Antialiasing)
    def point(p):
        return QPointF(width/2 + (p[0]-(a+u)/2)*scale,height/2 - (p[1]-(v+c)/2)*scale)
    def visible(layers):
        return layer is None or layers is None or layer in layers
    def poly(rings, color):
        path=QPainterPath()
        for ring in rings:
            path.addPolygon(QPolygonF([point(p) for p in ring]))
            path.closeSubpath()
        paint.fillPath(path,QColor(color))
    def line(pts,color,thick=1,style=Qt.SolidLine):
        pen=QPen(QColor(color),max(.8,thick),style,Qt.RoundCap,Qt.RoundJoin)
        paint.setPen(pen)
        paint.drawPolyline(QPolygonF([point(p) for p in pts]))
    def tint(n, color):
        return color if view.net is None or n==view.net else "#586773"
    try:
        base=pack_base(checkpoint,include_prior=False)
        frame=pack_frame(checkpoint, previous=prior)
        poly(base["outline"], "#192c32")
        line(base["outline"][0],"#97b5bb")
        for kind,layers,n,paths in base["obstacles"]:
            if visible(layers):
                poly(paths,"#783e48" if kind=="keepout" else tint(n,"#c59864"))
        for _,n,_,layers,_,ring in base["pads"]:
            if visible(layers):
                poly([ring],tint(n,"#fac170"))
        colors=("#ff7361","#62b6ff","#69d2af","#c1a4fc")
        for (i,n,pts),w in zip(frame["wires"],frame["widths"]):
            if layer is None or i==layer:
                line(pts,tint(n,colors[i%len(colors)]),scale*w)
        for i,ring in frame["drops"]:
            if layer is None or layer==i:
                poly([ring],colors[i%len(colors)])
        for pos,(_,n,radius,drill,layers) in zip(frame["vias"],frame["via_info"]):
            if visible(layers):
                radius=max(1.5,(radius or b.rules.via_diameter/2)*scale)
                paint.setPen(Qt.NoPen)
                paint.setBrush(QColor(tint(n,"#ffeea6")))
                paint.drawEllipse(point(pos),radius,radius)
                paint.setBrush(QColor("#142737"))
                hole=max(.6,drill*scale/2)
                paint.drawEllipse(point(pos),hole,hole)
        if pending:
            for row in view.pending():
                line([row["src"]["center"],row["dst"]["center"]],"#9fe6fa",1.35,Qt.DashLine)
        for key,color,style in (("removed","#ff86c4",Qt.DashLine),("changed","#ffeb41",Qt.SolidLine)):
            for i,n,pts in frame[key]:
                if layer is None or i==layer:
                    line(pts,color,2.5,style)
        paint.setBrush(Qt.NoBrush)
        for key,color in (("removed_vias","#ff86c4"),("changed_vias","#ffeb41")):
            for pos in frame[key]:
                paint.setPen(QPen(QColor(color),1.5))
                paint.drawEllipse(point(pos),4,4)
    finally:
        paint.end()
    buf=QBuffer()
    buf.open(QIODevice.WriteOnly)
    if not image.save(buf,"PNG"):
        raise ValueError("Falha ao renderizar o cobre.")
    return bytes(buf.data())
