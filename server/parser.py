"""Parser e serializador de mensagens IRC (RFC 1459 / 2812).

Formato:  [:prefixo] COMANDO [param ...] [:param final com espaços]

Três peças, todas sem I/O (fáceis de testar):
  - parse_line()    str  -> Message
  - format_message() Message/args -> str (sem \\r\\n)
  - LineBuffer      bytes do TCP -> linhas completas
"""
from dataclasses import dataclass, field

MAX_LINE = 512          # limite do protocolo, incluindo \r\n
MAX_CONTENT = MAX_LINE - 2
MAX_PARAMS = 15


class ParseError(ValueError):
    """Linha IRC inválida (por exemplo, vazia ou sem comando)."""


class BufferOverflow(Exception):
    """O cliente enviou demasiados bytes sem nenhum fim de linha."""


@dataclass
class Message:
    command: str
    params: list = field(default_factory=list)
    prefix: str | None = None

    def __str__(self):
        return format_message(self.command, *self.params, prefix=self.prefix)


def parse_line(line: str) -> Message:
    """Converte uma linha (sem \\r\\n) numa Message.

    - Tags IRCv3 (@...) iniciais são ignoradas.
    - O comando é normalizado para maiúsculas.
    - Espaços repetidos entre parâmetros são tolerados.
    - Tudo o que vem depois de ' :' é um único parâmetro (pode ter espaços).
    """
    line = line.strip("\r\n")

    if line.startswith("@"):                       # tags IRCv3: ignorar
        _, _, line = line.partition(" ")
    line = line.lstrip(" ")
    if not line:
        raise ParseError("linha vazia")

    prefix = None
    if line.startswith(":"):
        prefix, _, line = line[1:].partition(" ")
        line = line.lstrip(" ")
        if not prefix or not line:
            raise ParseError("prefixo sem comando")

    # separar o parâmetro final (' :texto') antes de dividir por espaços
    trailing = None
    if line.startswith(":"):                       # comando não pode começar por ':'
        raise ParseError("comando em falta")
    head, sep, rest = line.partition(" :")
    if sep:
        trailing = rest
    parts = head.split()                           # split() colapsa espaços
    if not parts:
        raise ParseError("comando em falta")

    command = parts[0].upper()
    params = parts[1:]
    if trailing is not None:
        params.append(trailing)
    if len(params) > MAX_PARAMS:
        # o RFC manda ignorar o excesso de parâmetros
        params = params[:MAX_PARAMS]
    return Message(command=command, params=params, prefix=prefix)


def format_message(command: str, *params: str, prefix: str | None = None,
                   trailing: bool = False) -> str:
    """Constrói uma linha IRC (sem \\r\\n).

    O último parâmetro leva ':' se estiver vazio, tiver espaços ou começar
    por ':' (ou sempre, com trailing=True: o que os servidores reais fazem em
    PRIVMSG, KICK, TOPIC...). Os restantes não podem ter espaços (ValueError).
    """
    out = []
    if prefix:
        out.append(f":{prefix}")
    out.append(command)
    for i, p in enumerate(params):
        p = str(p)
        last = i == len(params) - 1
        if any(c in p for c in "\r\n\0"):
            raise ValueError("parâmetro com caracteres proibidos")
        if last and (trailing or p == "" or " " in p or p.startswith(":")):
            out.append(f":{p}")
        elif " " in p or p == "" or p.startswith(":"):
            raise ValueError(f"parâmetro intermédio inválido: {p!r}")
        else:
            out.append(p)
    return " ".join(out)


def to_wire(line: str) -> bytes:
    """Linha -> bytes prontos a enviar: UTF-8, truncada a 510 bytes + \\r\\n."""
    data = line.encode("utf-8")[:MAX_CONTENT]
    # evitar cortar a meio de um carácter multibyte
    data = data.decode("utf-8", errors="ignore").encode("utf-8")
    return data + b"\r\n"


class LineBuffer:
    """Acumula bytes do TCP e devolve linhas completas.

    O TCP é um fluxo de bytes: uma linha pode chegar partida e várias podem
    chegar juntas. Este buffer resolve ambos os casos.

    - Aceita \\r\\n e \\n sozinho como fim de linha.
    - Linhas vazias são descartadas.
    - Linhas com mais de 510 bytes são truncadas (o resto é descartado).
    - Se se acumularem mais de `max_pending` bytes sem fim de linha,
      levanta BufferOverflow (cliente a enviar lixo / ataque).
    """

    def __init__(self, max_pending: int = 4096):
        self._buf = b""
        self.max_pending = max_pending
        self.truncated = 0          # nº de linhas truncadas (útil nas experiências)

    def feed(self, data: bytes) -> list[bytes]:
        self._buf += data
        lines = []
        while True:
            idx = self._buf.find(b"\n")
            if idx == -1:
                break
            raw, self._buf = self._buf[:idx], self._buf[idx + 1:]
            raw = raw.rstrip(b"\r")
            if not raw:
                continue
            if len(raw) > MAX_CONTENT:
                raw = raw[:MAX_CONTENT]
                self.truncated += 1
            lines.append(raw)
        if len(self._buf) > self.max_pending:
            raise BufferOverflow(f"{len(self._buf)} bytes sem fim de linha")
        return lines

    @property
    def pending(self) -> int:
        return len(self._buf)


def decode_line(raw: bytes) -> str:
    """bytes -> str. UTF-8, com substituição de bytes inválidos (nunca falha)."""
    return raw.decode("utf-8", errors="replace")
