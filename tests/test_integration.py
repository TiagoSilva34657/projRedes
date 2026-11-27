"""Testes de integração: arrancam o servidor numa porta livre e ligam clientes reais por TCP."""
import asyncio
from server.main import Server


class Cli:
    def __init__(self, reader, writer):
        self.r, self.w = reader, writer

    def send(self, text):
        self.w.write(text.encode() + b"\r\n")

    async def until(self, needle, timeout=2.0):
        """Lê linhas até encontrar uma que contenha `needle`; devolve todas as lidas."""
        got = []
        async def _read():
            while True:
                line = await self.r.readline()
                if not line:
                    raise ConnectionError(f"ligação fechada; recebido: {got}")
                got.append(line.decode().rstrip("\r\n"))
                if needle in got[-1]:
                    return got
        return await asyncio.wait_for(_read(), timeout)

    async def register(self, nick):
        self.send(f"NICK {nick}")
        self.send(f"USER {nick} 0 * :Teste {nick}")
        return await self.until(" 376 ")


def scenario(coro_fn, **server_kwargs):
    async def main():
        srv = Server(**server_kwargs)
        server = await asyncio.start_server(srv.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        clients = []
        async def connect():
            r, w = await asyncio.open_connection("127.0.0.1", port)
            cl = Cli(r, w); clients.append(cl); return cl
        try:
            await coro_fn(srv, connect)
        finally:
            for c in clients:
                c.w.close()
            server.close()
    asyncio.run(main())


def test_registo_envia_001_a_004_e_motd():
    async def t(srv, connect):
        a = await connect()
        lines = await a.register("ana")
        assert any(" 001 ana " in l for l in lines)
        assert any(" 004 ana " in l for l in lines)
    scenario(t)

def test_comando_antes_do_registo_da_451():
    async def t(srv, connect):
        a = await connect()
        a.send("JOIN #x")
        assert any(" 451 " in l for l in await a.until(" 451 "))
    scenario(t)

def test_cap_ls_responde_vazio_e_espera_cap_end():
    async def t(srv, connect):
        a = await connect()
        a.send("CAP LS 302")
        assert (await a.until("CAP"))[-1].endswith("CAP * LS :")
        a.send("NICK ana"); a.send("USER ana 0 * :A")
        a.send("PING sincronizar")
        lines = await a.until("PONG")
        assert not any(" 001 " in l for l in lines)       # ainda não registado
        a.send("CAP END")
        assert any(" 001 " in l for l in await a.until(" 376 "))
    scenario(t)

def test_nick_em_uso_433_ignorando_maiusculas():
    async def t(srv, connect):
        a, b = await connect(), await connect()
        await a.register("Ana[1]")
        b.send("NICK ana{1}")
        assert any(" 433 " in l for l in await b.until(" 433 "))
    scenario(t)

def test_fragmentacao_tcp_linha_partida_em_pedacos():
    async def t(srv, connect):
        a = await connect()
        for pedaco in (b"NI", b"CK ana\r\nUS", b"ER ana 0 * :A", b"na\r", b"\n"):
            a.w.write(pedaco); await a.w.drain(); await asyncio.sleep(0.03)
        assert any(" 001 ana " in l for l in await a.until(" 376 "))
    scenario(t)

def test_varias_linhas_num_so_segmento():
    async def t(srv, connect):
        a = await connect()
        a.w.write(b"NICK ana\r\nUSER ana 0 * :A\r\nJOIN #x\r\nPRIVMSG #x :oi\r\n")
        assert any("JOIN #x" in l for l in await a.until("366"))
    scenario(t)

def test_join_difunde_e_privmsg_chega_aos_outros_mas_nao_ao_emissor():
    async def t(srv, connect):
        a, b = await connect(), await connect()
        await a.register("ana"); await b.register("rui")
        a.send("JOIN #redes"); await a.until(" 366 ")
        b.send("JOIN #redes")
        assert any(":ana" not in l and "JOIN #redes" in l for l in await b.until(" 366 "))
        assert any(":rui!" in l and "JOIN #redes" in l for l in await a.until("JOIN #redes"))
        a.send("PRIVMSG #redes :olá rui")
        assert (await b.until("PRIVMSG"))[-1].endswith("PRIVMSG #redes :olá rui")
        a.send("PING fim")
        lines = await a.until("PONG")
        assert not any("PRIVMSG" in l for l in lines)      # sem eco para o emissor
    scenario(t)

def test_names_mostra_operador_e_membros():
    async def t(srv, connect):
        a, b = await connect(), await connect()
        await a.register("ana"); await b.register("rui")
        a.send("JOIN #x"); await a.until(" 366 ")
        b.send("JOIN #x")
        names = [l for l in await b.until(" 366 ") if " 353 " in l][0]
        assert names.endswith(":@ana rui")
    scenario(t)

def test_privmsg_privado_e_401():
    async def t(srv, connect):
        a, b = await connect(), await connect()
        await a.register("ana"); await b.register("rui")
        a.send("PRIVMSG rui :psst")
        assert (await b.until("PRIVMSG"))[-1].endswith("PRIVMSG rui :psst")
        a.send("PRIVMSG ninguem :oi")
        assert any(" 401 " in l for l in await a.until(" 401 "))
    scenario(t)

def test_moderado_bloqueia_sem_voz_e_permite_com_voz():
    async def t(srv, connect):
        a, b = await connect(), await connect()
        await a.register("ana"); await b.register("rui")
        a.send("JOIN #x"); await a.until(" 366 ")
        b.send("JOIN #x"); await b.until(" 366 ")
        a.send("MODE #x +m"); await b.until("MODE #x +m")
        b.send("PRIVMSG #x :posso?")
        assert any(" 404 " in l for l in await b.until(" 404 "))
        a.send("MODE #x +v rui"); await b.until("+v rui")
        b.send("PRIVMSG #x :agora sim")
        assert (await a.until("PRIVMSG"))[-1].endswith("agora sim")
    scenario(t)

def test_nao_operador_nao_pode_mudar_modos_nem_expulsar():
    async def t(srv, connect):
        a, b = await connect(), await connect()
        await a.register("ana"); await b.register("rui")
        a.send("JOIN #x"); await a.until(" 366 ")
        b.send("JOIN #x"); await b.until(" 366 ")
        b.send("MODE #x +m"); assert any(" 482 " in l for l in await b.until(" 482 "))
        b.send("KICK #x ana"); assert any(" 482 " in l for l in await b.until(" 482 "))
    scenario(t)

def test_kick_remove_o_alvo_e_avisa_o_canal():
    async def t(srv, connect):
        a, b = await connect(), await connect()
        await a.register("ana"); await b.register("rui")
        a.send("JOIN #x"); await a.until(" 366 ")
        b.send("JOIN #x"); await b.until(" 366 ")
        a.send("KICK #x rui :basta")
        assert (await b.until("KICK"))[-1].endswith("KICK #x rui :basta")
        assert not srv.state.find_channel("#x").has(srv.state.find_client("rui"))
    scenario(t)

def test_quit_avisa_os_vizinhos_e_liberta_o_nick():
    async def t(srv, connect):
        a, b = await connect(), await connect()
        await a.register("ana"); await b.register("rui")
        a.send("JOIN #x"); await a.until(" 366 ")
        b.send("JOIN #x"); await b.until(" 366 ")
        b.send("QUIT :adeus")
        assert any("QUIT :Quit: adeus" in l for l in await a.until("QUIT"))
        await asyncio.sleep(0.05)
        assert not srv.state.nick_in_use("rui")
    scenario(t)

def test_ligacao_cortada_sem_quit_e_limpa():
    async def t(srv, connect):
        a, b = await connect(), await connect()
        await a.register("ana"); await b.register("rui")
        a.send("JOIN #x"); await a.until(" 366 ")
        b.send("JOIN #x"); await b.until(" 366 ")
        b.w.close()
        assert any("QUIT" in l for l in await a.until("QUIT"))
    scenario(t)

def test_timeout_por_inatividade_envia_ping_e_desliga():
    async def t(srv, connect):
        a, b = await connect(), await connect()
        await a.register("ana"); await b.register("rui")
        a.send("JOIN #x"); await a.until(" 366 ")
        b.send("JOIN #x"); await b.until(" 366 ")
        # 'a' responde a PINGs; 'b' fica calado
        async def responder():
            while True:
                l = (await a.r.readline()).decode()
                if l.startswith("PING"):
                    a.send("PONG " + l.split()[1])
        task = asyncio.create_task(responder())
        lines = await b.until("Ping timeout", timeout=2.0)
        assert any(l.startswith("PING") for l in lines)
        task.cancel()
    scenario(t, ping_interval=0.15)

def test_comando_desconhecido_421_e_servidor_continua_vivo():
    async def t(srv, connect):
        a = await connect(); await a.register("ana")
        a.send("FOOBAR x")
        assert any(" 421 " in l for l in await a.until(" 421 "))
        a.send("PING ok")
        await a.until("PONG")
    scenario(t)

def test_topic_com_modo_t_so_operador():
    async def t(srv, connect):
        a, b = await connect(), await connect()
        await a.register("ana"); await b.register("rui")
        a.send("JOIN #x"); await a.until(" 366 ")
        b.send("JOIN #x"); await b.until(" 366 ")
        a.send("MODE #x +t"); await b.until("+t")
        b.send("TOPIC #x :golpe"); assert any(" 482 " in l for l in await b.until(" 482 "))
        a.send("TOPIC #x :Redes 2026")
        assert (await b.until("TOPIC"))[-1].endswith("TOPIC #x :Redes 2026")
    scenario(t)
