"""Optional support for Astra. Copy a Pix key only on an explicit button press."""

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QLabel, QPushButton,
                               QScrollArea, QSizePolicy, QVBoxLayout, QWidget)


# This is a public receiving address, never a credential. Keep the displayed
# and copied values identical. Project files and MCP clients cannot override it.
PIX_KEY = "90423d45-f4c7-4f68-bbe1-c2241191f242"


_STYLE = """
QWidget#donations {background:#101d2b;}
QWidget#donations QLabel {background:transparent;color:#bcd0df;font:11pt 'Segoe UI';}
QWidget#donations QLabel#heading {color:#f4f9ff;font:600 23pt 'Segoe UI';}
QWidget#donations QLabel#kicker {color:#71dad6;font:600 10pt 'Segoe UI';}
QWidget#donations QFrame#details {background:#182b3e;border:1px solid #335068;border-radius:14px;}
QWidget#donations QLabel#section {color:#f5faff;font:600 14pt 'Segoe UI';}
QWidget#donations QLabel#value {color:#f5faff;font:12pt 'Consolas';
    background:#101d2b;border:1px solid #335068;border-radius:6px;padding:12px;}
QWidget#donations QPushButton {background:#75ded4;color:#0a2831;border:2px solid #75ded4;
    font:600 11pt 'Segoe UI';border-radius:6px;padding:8px 14px;min-height:24px;}
QWidget#donations QPushButton:hover {background:#a0f0e9;}
QWidget#donations QPushButton:focus {border-color:#f6c480;}
QWidget#donations QPushButton:pressed {background:#53c6ba;}
QWidget#donations QLabel#note {color:#aec4d7;font:10pt 'Segoe UI';}
"""

_CUP = b"""<svg xmlns="http://www.w3.org/2000/svg" width="96" height="84" viewBox="0 0 96 84">
  <g fill="none" stroke-linejoin="round" stroke-linecap="round" stroke-width="4">
    <path stroke="#75ded4" d="M15 34h56v11q0 24-27 24h-2Q15 69 15 45Z M71 39h7a9 9 0 0 1 0 18H69M12 76h65"/>
    <g stroke="#f6c480" stroke-width="3">
      <path d="M29 25v-7l-8-8m22 15V7m14 18v-7l8-8"/>
      <circle cx="20" cy="9" r="3"/><circle cx="43" cy="6" r="3"/><circle cx="66" cy="9" r="3"/>
    </g>
  </g>
</svg>"""


def _label(text, name="", wrap=False):
    label = QLabel()
    label.setObjectName(name)
    label.setTextFormat(Qt.PlainText)
    label.setText(text)
    label.setWordWrap(wrap)
    return label


class DonationTab(QScrollArea):
    def __init__(self):
        super().__init__()
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.NoFrame)
        page = QWidget()
        page.setObjectName("donations")
        page.setStyleSheet(_STYLE)
        self.setWidget(page)
        outer = QVBoxLayout(page)
        outer.setContentsMargins(24, 28, 24, 28)
        outer.addStretch()
        body = QWidget()
        body.setMaximumWidth(660)
        body.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(body, 1000)
        row.addStretch(1)
        outer.addLayout(row)
        outer.addStretch()
        layout = QVBoxLayout(body)
        layout.setSpacing(16)
        title = QHBoxLayout()
        words = QVBoxLayout()
        words.addWidget(_label("APOIE O ASTRA", "kicker"))
        words.addWidget(_label("Que tal um café?", "heading", True))
        title.addLayout(words, 1)
        cup = QPixmap()
        if cup.loadFromData(_CUP, "SVG"):
            icon = QLabel()
            icon.setPixmap(cup)
            title.addWidget(icon)
        layout.addLayout(title)
        layout.addWidget(_label(
            "Se o Astra poupou seu tempo no roteamento, você pode apoiar o projeto "
            "com um café. A contribuição é voluntária e você escolhe o valor.",
            wrap=True))

        card = QFrame()
        card.setObjectName("details")
        details = QVBoxLayout(card)
        details.setContentsMargins(24, 20, 24, 22)
        details.setSpacing(14)
        details.addWidget(_label("Chave Pix aleatória", "section"))
        self.key_label = _label(PIX_KEY, "value", True)
        self.key_label.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.key_label.setAccessibleName("Chave Pix aleatória")
        details.addWidget(self.key_label)
        self.copy_button = QPushButton("Copiar chave Pix")
        self.copy_button.setCursor(Qt.PointingHandCursor)
        self.copy_button.clicked.connect(self._copy)
        self.reset = QTimer(self)
        self.reset.setSingleShot(True)
        self.reset.timeout.connect(lambda: self.copy_button.setText("Copiar chave Pix"))
        details.addWidget(self.copy_button)
        details.addWidget(_label(
            "No aplicativo do seu banco, escolha Pix por chave aleatória, cole a chave "
            "e confira o destinatário antes de confirmar.", "note", True))
        layout.addWidget(card)
        layout.addWidget(_label("Obrigado por usar o Astra. Todos os recursos são gratuitos.", "note", True))

    def _copy(self):
        clipboard = QApplication.clipboard()
        clipboard.setText(PIX_KEY)
        success = clipboard.text() == PIX_KEY
        self.copy_button.setText("Chave Pix copiada" if success else "Selecione e copie a chave acima")
        self.reset.start(2200)
