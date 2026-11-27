"""Servidor IRC (versão 0.1).

Uso:
    python -m server.main                       # 0.0.0.0:6667
    python -m server.main --port 6668 --log sessao.log

Comandos: CAP PASS NICK USER PING PONG QUIT JOIN PART PRIVMSG NOTICE
          NAMES LIST WHO WHOIS MODE (+m +t +o +v) TOPIC KICK

Cada linha recebida (>>) e enviada (<<) vai para o log com timestamp e id da
ligação: é a "prova" do que passa na rede e o que alimenta o ecrã da demo.
"""
import argparse
import asyncio
import itertools
import logging
import socket
import time
from dataclasses import dataclass

from .parser import (BufferOverflow, LineBuffer, ParseError, decode_line,
                     format_message, parse_line, to_wire)
from .state import Client, IRCError, State, irc_lower, is_channel

log = logging.getLogger("irc")
VERSION = "pyirc-0.1"
PRE_REGISTRATION = {"CAP", "PASS", "NICK", "USER", "PING", "PONG", "QUIT"}


@dataclass(eq=False)
class Conn(Client):
    """Client + estado da ligação TCP."""
    last_seen: float = 0.0
    pinged: bool = False
    cap_negotiating: bool = False
    quitting: bool = False


def _toggle(collection: set, item, adding: bool) -> bool:
    """Adiciona/remove; devolve True se houve mudança real."""
    if adding and item not in collection:
        collection.add(item)
        return True
    if not adding and item in collection:
        collection.discard(item)
        return True
    return False


class Server:
    def __init__(self, name="irc.local", network="RedesIRC", ping_interval=60.0):
        self.name = name
        self.network = network
        self.ping_interval = ping_interval
        self.state = State()
        self.created = time.strftime("%Y-%m-%d %H:%M:%S")
        self.stats = {"connections": 0, "lines_in": 0, "lines_out": 0}
        self._ids = itertools.count(1)
        self.handlers = {
            "CAP": self.cmd_cap, "PASS": lambda c, m: None,
            "NICK": self.cmd_nick, "USER": self.cmd_user,
            "PING": self.cmd_ping, "PONG": lambda c, m: None,
            "QUIT": self.cmd_quit, "JOIN": self.cmd_join, "PART": self.cmd_part,
            "PRIVMSG": self.cmd_msg, "NOTICE": self.cmd_msg,
            "NAMES": self.cmd_names, "LIST": self.cmd_list, "WHO": self.cmd_who,
            "WHOIS": self.cmd_whois, "MODE": self.cmd_mode,
            "TOPIC": self.cmd_topic, "KICK": self.cmd_kick,
        }

    # ------------------------------------------------------------ envio
    def send(self, c: Conn, line: str):
        w = c.conn
        if w is None or w.is_closing():
            return
        w.write(to_wire(line))
        self.stats["lines_out"] += 1
        log.info("#%d << %s", c.id, line)

    def send_many(self, clients, line: str, skip=None):
        for c in list(clients):
            if c is not skip:
                self.send(c, line)

    def num(self, c: Conn, code: int, *params, trailing=False):
        self.send(c, format_message(f"{code:03d}", c.nick, *params,
                                    prefix=self.name, trailing=trailing))

    def need(self, c, msg, n) -> bool:
        if len(msg.params) < n:
            self.num(c, 461, msg.command, "Not enough parameters")
            return False
        return True

    def peers(self, c: Conn) -> set:
        """O próprio cliente + todos os que partilham um canal com ele."""
        out = {c}
        for key in c.channels:
            out.update(self.state.channels[key].clients())
        return out

    # ------------------------------------------------------- ligação TCP
    async def handle(self, reader, writer):
        peer = writer.get_extra_info("peername")
        c = Conn(id=next(self._ids), host=peer[0] if peer else "unknown",
                 conn=writer, last_seen=time.monotonic())
        self.stats["connections"] += 1
        log.info("#%d ligado de %s", c.id, peer)
        buf = LineBuffer()
        try:
            while not c.quitting:
                try:
                    data = await asyncio.wait_for(reader.read(4096), self.ping_interval)
                except asyncio.TimeoutError:
                    if c.pinged:
                        self.disconnect(c, "Ping timeout")
                        break
                    c.pinged = True
                    self.send(c, format_message("PING", self.name))
                    continue
                if not data:
                    break
                c.last_seen, c.pinged = time.monotonic(), False
                try:
                    raws = buf.feed(data)
                except BufferOverflow:
                    self.disconnect(c, "Excess Flood")
                    break
                for raw in raws:
                    if c.quitting:
                        break
                    line = decode_line(raw).replace("\0", "")
                    self.stats["lines_in"] += 1
                    log.info("#%d >> %s", c.id, line)
                    try:
                        msg = parse_line(line)
                    except ParseError:
                        continue
                    try:
                        self.dispatch(c, msg)
                    except Exception:           # um bug num handler não derruba o servidor
                        log.exception("#%d erro a tratar %r", c.id, line)
        except (ConnectionError, OSError):
            pass
        finally:
            self.disconnect(c, "Connection closed")
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            log.info("#%d desligado", c.id)

    def disconnect(self, c: Conn, reason: str):
        """Idempotente: avisa os vizinhos, limpa o estado e fecha o socket."""
        if c.quitting:
            return
        c.quitting = True
        was_registered = c.registered
        neighbours = self.state.remove_client(c)
        if was_registered:
            self.send_many(neighbours, format_message("QUIT", f"Quit: {reason}", prefix=c.prefix, trailing=True))
        self.send(c, format_message("ERROR", f"Closing Link: {c.host} ({reason})", trailing=True))
        if c.conn is not None:
            c.conn.close()

    def dispatch(self, c: Conn, msg):
        if not c.registered and msg.command not in PRE_REGISTRATION:
            self.num(c, 451, "You have not registered")
            return
        handler = self.handlers.get(msg.command)
        if handler is None:
            self.num(c, 421, msg.command, "Unknown command")
            return
        handler(c, msg)

    # ----------------------------------------------------------- registo
    def cmd_cap(self, c, msg):
        sub = msg.params[0].upper() if msg.params else ""
        if sub == "LS":
            c.cap_negotiating = not c.registered
            self.send(c, format_message("CAP", c.nick, "LS", "", prefix=self.name))
        elif sub == "LIST":
            self.send(c, format_message("CAP", c.nick, "LIST", "", prefix=self.name))
        elif sub == "REQ":
            c.cap_negotiating = not c.registered
            wanted = msg.params[1] if len(msg.params) > 1 else ""
            self.send(c, format_message("CAP", c.nick, "NAK", wanted, prefix=self.name))
        elif sub == "END":
            c.cap_negotiating = False
            self.try_register(c)
        else:
            self.num(c, 410, sub, "Invalid CAP command")

    def cmd_nick(self, c, msg):
        if not msg.params:
            return self.num(c, 431, "No nickname given")
        new = msg.params[0]
        old_prefix = c.prefix
        try:
            self.state.set_nick(c, new)
        except IRCError as e:
            return self.num(c, e.numeric, new, e.text)
        if c.registered:
            self.send_many(self.peers(c), format_message("NICK", new, prefix=old_prefix))
        else:
            self.try_register(c)

    def cmd_user(self, c, msg):
        if c.registered:
            return self.num(c, 462, "You may not reregister")
        if not self.need(c, msg, 4):
            return
        c.username, c.realname = msg.params[0], msg.params[3]
        self.try_register(c)

    def try_register(self, c: Conn):
        if c.registered or c.cap_negotiating or c.nick == "*" or c.username is None:
            return
        c.registered = True
        self.num(c, 1, f"Welcome to the {self.network} IRC Network {c.prefix}")
        self.num(c, 2, f"Your host is {self.name}, running version {VERSION}")
        self.num(c, 3, f"This server was created {self.created}")
        self.num(c, 4, self.name, VERSION, "o", "mt")
        self.num(c, 5, "CASEMAPPING=rfc1459", "CHANTYPES=#&", "NICKLEN=30",
                 "CHANNELLEN=50", f"NETWORK={self.network}", "CHANMODES=,,,mt",
                 "PREFIX=(ov)@+", "are supported by this server")
        self.num(c, 375, f"- {self.name} Message of the day -")
        self.num(c, 372, "- Servidor de testes (projeto de Redes)")
        self.num(c, 376, "End of /MOTD command.")

    def cmd_ping(self, c, msg):
        if not msg.params:
            return self.num(c, 409, "No origin specified")
        self.send(c, format_message("PONG", self.name, msg.params[0], prefix=self.name, trailing=True))

    def cmd_quit(self, c, msg):
        self.disconnect(c, msg.params[0] if msg.params else "Client Quit")

    # ------------------------------------------------------------ canais
    def send_topic(self, c, ch):
        if ch.topic:
            self.num(c, 332, ch.name, ch.topic)
        else:
            self.num(c, 331, ch.name, "No topic is set")

    def send_names(self, c, ch):
        self.num(c, 353, "=", ch.name, ch.names_str(), trailing=True)
        self.num(c, 366, ch.name, "End of /NAMES list.")

    def cmd_join(self, c, msg):
        if not self.need(c, msg, 1):
            return
        for name in msg.params[0].split(","):
            try:
                ch, already = self.state.join(c, name)
            except IRCError as e:
                self.num(c, e.numeric, name, e.text)
                continue
            if already:
                continue
            self.send_many(ch.clients(), format_message("JOIN", ch.name, prefix=c.prefix))
            self.send_topic(c, ch)
            self.send_names(c, ch)

    def cmd_part(self, c, msg):
        if not self.need(c, msg, 1):
            return
        reason = [msg.params[1]] if len(msg.params) > 1 else []
        for name in msg.params[0].split(","):
            ch = self.state.find_channel(name)
            recipients = ch.clients() if ch else []
            try:
                self.state.part(c, name)
            except IRCError as e:
                self.num(c, e.numeric, name, e.text)
                continue
            self.send_many(recipients, format_message("PART", ch.name, *reason, prefix=c.prefix, trailing=True))

    def cmd_names(self, c, msg):
        if not msg.params:
            return self.num(c, 366, "*", "End of /NAMES list.")
        for name in msg.params[0].split(","):
            ch = self.state.find_channel(name)
            if ch:
                self.send_names(c, ch)
            else:
                self.num(c, 366, name, "End of /NAMES list.")

    def cmd_list(self, c, msg):
        self.num(c, 321, "Channel", "Users  Name")
        for ch in list(self.state.channels.values()):
            self.num(c, 322, ch.name, str(len(ch.members)), ch.topic)
        self.num(c, 323, "End of /LIST")

    def cmd_topic(self, c, msg):
        if not self.need(c, msg, 1):
            return
        ch = self.state.find_channel(msg.params[0])
        if ch is None:
            return self.num(c, 403, msg.params[0], "No such channel")
        if len(msg.params) == 1:
            return self.send_topic(c, ch)
        if not ch.has(c):
            return self.num(c, 442, ch.name, "You're not on that channel")
        if "t" in ch.modes and not ch.is_op(c):
            return self.num(c, 482, ch.name, "You're not channel operator")
        ch.topic, ch.topic_who = msg.params[1], c.nick
        self.send_many(ch.clients(), format_message("TOPIC", ch.name, ch.topic, prefix=c.prefix, trailing=True))

    def cmd_kick(self, c, msg):
        if not self.need(c, msg, 2):
            return
        ch = self.state.find_channel(msg.params[0])
        if ch is None:
            return self.num(c, 403, msg.params[0], "No such channel")
        if not ch.has(c):
            return self.num(c, 442, ch.name, "You're not on that channel")
        if not ch.is_op(c):
            return self.num(c, 482, ch.name, "You're not channel operator")
        target = self.state.find_client(msg.params[1])
        if target is None or not ch.has(target):
            return self.num(c, 441, msg.params[1], ch.name, "They aren't on that channel")
        reason = msg.params[2] if len(msg.params) > 2 else c.nick
        self.send_many(ch.clients(), format_message("KICK", ch.name, target.nick, reason, prefix=c.prefix, trailing=True))
        self.state.part(target, ch.name)

    # ------------------------------------------------------------- modos
    def cmd_mode(self, c, msg):
        if not self.need(c, msg, 1):
            return
        target = msg.params[0]
        if not is_channel(target):
            return self.num(c, 221, "+")
        ch = self.state.find_channel(target)
        if ch is None:
            return self.num(c, 403, target, "No such channel")
        if len(msg.params) == 1:
            return self.num(c, 324, ch.name, "+" + "".join(sorted(ch.modes)))
        if msg.params[1].lstrip("+-") == "b":            # lista de bans: vazia
            return self.num(c, 368, ch.name, "End of channel ban list")
        if not ch.is_op(c):
            return self.num(c, 482, ch.name, "You're not channel operator")
        self.apply_modes(c, ch, msg.params[1], list(msg.params[2:]))

    def apply_modes(self, c, ch, flags, args):
        adding, changes, out_args = True, [], []
        for f in flags:
            if f in "+-":
                adding = f == "+"
            elif f in "mt":
                if _toggle(ch.modes, f, adding):
                    changes.append(("+" if adding else "-", f))
            elif f in "ov":
                if not args:
                    continue
                nick = args.pop(0)
                t = self.state.find_client(nick)
                if t is None:
                    self.num(c, 401, nick, "No such nick/channel")
                elif not ch.has(t):
                    self.num(c, 441, nick, ch.name, "They aren't on that channel")
                elif _toggle(ch.members[t.key][1], f, adding):
                    changes.append(("+" if adding else "-", f))
                    out_args.append(t.nick)
            else:
                self.num(c, 472, f, "is unknown mode char to me")
        if not changes:
            return
        s, last = "", None
        for sign, f in changes:
            if sign != last:
                s, last = s + sign, sign
            s += f
        self.send_many(ch.clients(), format_message("MODE", ch.name, s, *out_args, prefix=c.prefix))

    # ---------------------------------------------------------- mensagens
    def cmd_msg(self, c, msg):
        notice = msg.command == "NOTICE"          # NOTICE nunca gera respostas de erro
        if len(msg.params) < 2:
            if not notice:
                if not msg.params:
                    self.num(c, 411, f"No recipient given ({msg.command})")
                else:
                    self.num(c, 412, "No text to send")
            return
        text = msg.params[1]
        for target in msg.params[0].split(","):
            line = format_message(msg.command, target, text, prefix=c.prefix, trailing=True)
            if is_channel(target):
                ch = self.state.find_channel(target)
                if ch is None:
                    err = (403, "No such channel")
                elif not ch.has(c) or ("m" in ch.modes and not ch.has_voice(c)):
                    err = (404, "Cannot send to channel")
                else:
                    self.send_many(ch.clients(), line, skip=c)
                    continue
            else:
                t = self.state.find_client(target)
                if t is not None:
                    self.send(t, line)
                    continue
                err = (401, "No such nick/channel")
            if not notice:
                self.num(c, err[0], target, err[1])

    def cmd_who(self, c, msg):
        mask = msg.params[0] if msg.params else "*"
        ch = self.state.find_channel(mask) if is_channel(mask) else None
        if ch:
            members = [(m, ch.name, "@" if "o" in modes else "") for m, modes in ch.members.values()]
        else:
            t = self.state.find_client(mask)
            members = [(t, "*", "")] if t else []
        for m, chname, op in members:
            self.num(c, 352, chname, m.username or "~u", m.host, self.name, m.nick,
                     "H" + op, f"0 {m.realname or m.nick}")
        self.num(c, 315, mask, "End of /WHO list.")

    def cmd_whois(self, c, msg):
        if not self.need(c, msg, 1):
            return
        nick = msg.params[-1]
        t = self.state.find_client(nick)
        if t is None:
            self.num(c, 401, nick, "No such nick/channel")
        else:
            self.num(c, 311, t.nick, t.username or "~u", t.host, "*", t.realname or t.nick)
            self.num(c, 312, t.nick, self.name, self.network)
        self.num(c, 318, nick, "End of /WHOIS list.")


# ------------------------------------------------------------------ arranque
def local_ips() -> list:
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))                 # não envia nada; só escolhe a interface
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        ips.update(i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET))
    except OSError:
        pass
    return sorted(i for i in ips if not i.startswith("127."))


async def run(args):
    srv = Server(name=args.name, ping_interval=args.ping_interval)
    server = await asyncio.start_server(srv.handle, args.host, args.port)
    log.info("Servidor à escuta em %s:%d", args.host, args.port)
    for ip in local_ips():
        log.info("  ligar de outro dispositivo: %s porta %d", ip, args.port)
    async with server:
        await server.serve_forever()


def main():
    p = argparse.ArgumentParser(description="Servidor IRC de teste")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=6667)
    p.add_argument("--name", default="irc.local")
    p.add_argument("--ping-interval", type=float, default=60.0,
                   help="segundos de silêncio antes de enviar PING (e o mesmo até desligar)")
    p.add_argument("--log", help="ficheiro onde guardar o log de linhas")
    args = p.parse_args()
    handlers = [logging.StreamHandler()]
    if args.log:
        handlers.append(logging.FileHandler(args.log, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s.%(msecs)03d %(message)s", datefmt="%H:%M:%S")
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
