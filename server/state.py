"""Estado do servidor IRC: clientes, canais e as regras de nomes.

Sem I/O. Cada Client tem um campo `conn` opaco (o StreamWriter do asyncio),
que o state.py nunca toca. Assim o estado testa-se sem rede.

Chaves dos dicionários: o nome *normalizado* com irc_lower().
O nome original (com as maiúsculas que o utilizador escolheu) guarda-se à parte
e é esse que se mostra aos outros.
"""
import re
from dataclasses import dataclass, field

MAX_NICK = 30
MAX_CHANNEL = 50

# ---------------------------------------------------------------- case mapping
# RFC 1459 ("rfc1459" casemapping): além de A-Z -> a-z, os caracteres
# [ ] \ ~ são as versões maiúsculas de { } | ^.
_RFC1459 = str.maketrans({"[": "{", "]": "}", "\\": "|", "~": "^"})


def irc_lower(s: str) -> str:
    """Normaliza um nick ou canal para comparação (só ASCII, estilo IRC)."""
    ascii_lower = "".join(c.lower() if "A" <= c <= "Z" else c for c in s)
    return ascii_lower.translate(_RFC1459)


# ------------------------------------------------------------------ validação
_SPECIAL = r"\[\]\\`_^{|}"
_NICK_RE = re.compile(rf"^[A-Za-z{_SPECIAL}][A-Za-z0-9\-{_SPECIAL}]*$")


def valid_nick(nick: str) -> bool:
    return 0 < len(nick) <= MAX_NICK and bool(_NICK_RE.match(nick))


def valid_channel(name: str) -> bool:
    if not (2 <= len(name) <= MAX_CHANNEL) or name[0] not in "#&":
        return False
    return not any(c in name for c in " ,\x07\r\n\0")


def is_channel(target: str) -> bool:
    return bool(target) and target[0] in "#&"


# --------------------------------------------------------------------- erros
class IRCError(Exception):
    """Erro com o código numérico a devolver ao cliente."""

    def __init__(self, numeric: int, text: str = ""):
        super().__init__(f"{numeric} {text}")
        self.numeric = numeric
        self.text = text


# --------------------------------------------------------------------- modelos
@dataclass(eq=False)
class Client:
    id: int
    host: str = "unknown"
    conn: object = None
    nick: str = "*"
    username: str | None = None
    realname: str | None = None
    registered: bool = False
    channels: set = field(default_factory=set)   # nomes normalizados

    @property
    def key(self) -> str:
        return irc_lower(self.nick)

    @property
    def prefix(self) -> str:
        return f"{self.nick}!{self.username or '~u'}@{self.host}"


@dataclass(eq=False)
class Channel:
    name: str
    topic: str = ""
    topic_who: str = ""
    modes: set = field(default_factory=set)      # {'i','m','t','k','l'...}
    key: str | None = None
    limit: int | None = None
    # nick normalizado -> (Client, {'o','v'})
    members: dict = field(default_factory=dict)
    invited: set = field(default_factory=set)    # nicks normalizados

    def has(self, client: Client) -> bool:
        return client.key in self.members

    def is_op(self, client: Client) -> bool:
        m = self.members.get(client.key)
        return bool(m and "o" in m[1])

    def has_voice(self, client: Client) -> bool:
        m = self.members.get(client.key)
        return bool(m and ({"o", "v"} & m[1]))

    def clients(self) -> list:
        return [c for c, _ in self.members.values()]

    def names_str(self) -> str:
        """Conteúdo do 353: @op, +voz, ou nada, antes de cada nick."""
        out = []
        for c, modes in sorted(self.members.values(), key=lambda m: m[0].key):
            p = "@" if "o" in modes else "+" if "v" in modes else ""
            out.append(p + c.nick)
        return " ".join(out)


# ----------------------------------------------------------------------- estado
class State:
    def __init__(self):
        self.clients: dict[str, Client] = {}     # nick normalizado -> Client
        self.channels: dict[str, Channel] = {}   # canal normalizado -> Channel

    # ---- nicks ----
    def nick_in_use(self, nick: str) -> bool:
        return irc_lower(nick) in self.clients

    def set_nick(self, client: Client, new: str) -> str | None:
        """Define ou muda o nick. Devolve o nick antigo (ou None se era o primeiro).

        Levanta IRCError(432) se inválido, IRCError(433) se estiver em uso.
        Mudar só as maiúsculas do próprio nick é permitido.
        """
        if not valid_nick(new):
            raise IRCError(432, "Erroneous nickname")
        new_key = irc_lower(new)
        holder = self.clients.get(new_key)
        if holder is not None and holder is not client:
            raise IRCError(433, "Nickname is already in use")

        old_nick = client.nick if client.nick != "*" else None
        old_key = client.key if old_nick else None

        if old_key and old_key != new_key:
            del self.clients[old_key]
            for ch_key in client.channels:               # re-indexar nos canais
                members = self.channels[ch_key].members
                members[new_key] = members.pop(old_key)
        client.nick = new
        self.clients[new_key] = client
        return old_nick

    def find_client(self, nick: str) -> Client | None:
        return self.clients.get(irc_lower(nick))

    # ---- canais ----
    def find_channel(self, name: str) -> Channel | None:
        return self.channels.get(irc_lower(name))

    def join(self, client: Client, name: str) -> tuple[Channel, bool]:
        """Põe o cliente no canal (criando-o se for preciso).

        Devolve (canal, já_estava_lá). O primeiro membro fica operador.
        As verificações de +i/+k/+l ficam nos handlers (próximo passo).
        """
        if not valid_channel(name):
            raise IRCError(476, "Bad Channel Mask")
        key = irc_lower(name)
        ch = self.channels.get(key)
        if ch is None:
            ch = self.channels[key] = Channel(name=name)
            modes = {"o"}
        else:
            if ch.has(client):
                return ch, True
            modes = set()
        ch.members[client.key] = (client, modes)
        ch.invited.discard(client.key)
        client.channels.add(key)
        return ch, False

    def part(self, client: Client, name: str) -> Channel:
        """Tira o cliente do canal. Levanta 403 (não existe) ou 442 (não está lá)."""
        key = irc_lower(name)
        ch = self.channels.get(key)
        if ch is None:
            raise IRCError(403, "No such channel")
        if not ch.has(client):
            raise IRCError(442, "You're not on that channel")
        self._remove_member(client, key, ch)
        return ch

    def _remove_member(self, client: Client, ch_key: str, ch: Channel):
        del ch.members[client.key]
        client.channels.discard(ch_key)
        if not ch.members:
            del self.channels[ch_key]            # canal vazio desaparece

    def remove_client(self, client: Client) -> set:
        """Remove o cliente de tudo (QUIT / ligação caída).

        Devolve o conjunto de outros clientes que partilhavam algum canal com
        ele, para o handler lhes enviar o QUIT uma só vez cada.
        """
        neighbours = set()
        for ch_key in list(client.channels):
            ch = self.channels[ch_key]
            neighbours.update(c for c in ch.clients() if c is not client)
            self._remove_member(client, ch_key, ch)
        if client.nick != "*" and self.clients.get(client.key) is client:
            del self.clients[client.key]
        return neighbours
