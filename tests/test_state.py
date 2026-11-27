import pytest
from server.state import (State, Client, IRCError, irc_lower, valid_nick,
                          valid_channel, is_channel)


def mk(state, nick, n=[0]):
    n[0] += 1
    c = Client(id=n[0], host="h")
    c.username = nick
    state.set_nick(c, nick)
    return c


# ---------------------------------------------------------------- casemapping
def test_irc_lower_basico():
    assert irc_lower("Ana") == "ana"

def test_irc_lower_escandinavo():
    assert irc_lower("Ana[1]") == irc_lower("ana{1}") == "ana{1}"
    assert irc_lower("A\\B~") == "a|b^"

def test_irc_lower_nao_toca_em_nao_ascii():
    assert irc_lower("JOÃO") == "joÃo"      # só A-Z ASCII

@pytest.mark.parametrize("n,ok", [
    ("ana", True), ("Ana_1", True), ("[bot]", True), ("a-b", True),
    ("1ana", False), ("-ana", False), ("", False), ("a b", False),
    ("a" * 30, True), ("a" * 31, False), ("ana!", False), ("ana,rui", False),
])
def test_valid_nick(n, ok):
    assert valid_nick(n) is ok

@pytest.mark.parametrize("c,ok", [
    ("#redes", True), ("&local", True), ("redes", False), ("#", False),
    ("#a b", False), ("#a,b", False), ("#a\x07", False), ("#" + "a" * 50, False),
])
def test_valid_channel(c, ok):
    assert valid_channel(c) is ok

def test_is_channel():
    assert is_channel("#a") and is_channel("&a") and not is_channel("ana") and not is_channel("")


# ---------------------------------------------------------------------- nicks
def test_set_nick_primeiro_devolve_none():
    s = State(); c = Client(id=1)
    assert s.set_nick(c, "Ana") is None
    assert s.find_client("ANA") is c

def test_nick_em_uso_433_com_casemapping():
    s = State(); mk(s, "Ana[1]")
    c2 = Client(id=99)
    with pytest.raises(IRCError) as e:
        s.set_nick(c2, "ana{1}")
    assert e.value.numeric == 433

def test_nick_invalido_432():
    with pytest.raises(IRCError) as e:
        State().set_nick(Client(id=1), "1abc")
    assert e.value.numeric == 432

def test_mudar_nick_liberta_o_antigo_e_devolve_antigo():
    s = State(); a = mk(s, "ana")
    assert s.set_nick(a, "ani") == "ana"
    assert not s.nick_in_use("ana") and s.nick_in_use("ani")

def test_mudar_so_maiusculas_do_proprio_nick_e_permitido():
    s = State(); a = mk(s, "ana")
    s.set_nick(a, "ANA")
    assert a.nick == "ANA" and s.find_client("ana") is a

def test_mudar_nick_reindexa_membros_dos_canais():
    s = State(); a = mk(s, "ana")
    ch, _ = s.join(a, "#x")
    s.set_nick(a, "ani")
    assert "ani" in ch.members and "ana" not in ch.members
    assert ch.is_op(a)


# --------------------------------------------------------------------- canais
def test_join_cria_canal_e_primeiro_e_operador():
    s = State(); a = mk(s, "ana")
    ch, already = s.join(a, "#Redes")
    assert not already and ch.is_op(a)
    assert s.find_channel("#redes") is ch and ch.name == "#Redes"

def test_segundo_nao_e_operador():
    s = State(); a, b = mk(s, "ana"), mk(s, "rui")
    s.join(a, "#x"); ch, _ = s.join(b, "#X")
    assert not ch.is_op(b) and ch.has(b)

def test_join_repetido_devolve_ja_estava():
    s = State(); a = mk(s, "ana"); s.join(a, "#x")
    assert s.join(a, "#x")[1] is True

def test_join_canal_invalido_476():
    s = State(); a = mk(s, "ana")
    with pytest.raises(IRCError) as e:
        s.join(a, "semhash")
    assert e.value.numeric == 476

def test_part_remove_e_apaga_canal_vazio():
    s = State(); a = mk(s, "ana"); s.join(a, "#x")
    s.part(a, "#x")
    assert s.find_channel("#x") is None and not a.channels

def test_part_canal_inexistente_403_e_nao_membro_442():
    s = State(); a, b = mk(s, "ana"), mk(s, "rui")
    with pytest.raises(IRCError) as e:
        s.part(a, "#nao")
    assert e.value.numeric == 403
    s.join(a, "#x")
    with pytest.raises(IRCError) as e:
        s.part(b, "#x")
    assert e.value.numeric == 442

def test_names_str_com_prefixos():
    s = State(); a, b, c = mk(s, "ana"), mk(s, "rui"), mk(s, "eva")
    s.join(a, "#x"); ch, _ = s.join(b, "#x"); s.join(c, "#x")
    ch.members[c.key][1].add("v")
    assert ch.names_str() == "@ana +eva rui"

def test_remove_client_devolve_vizinhos_sem_duplicados():
    s = State(); a, b, c = mk(s, "ana"), mk(s, "rui"), mk(s, "eva")
    for ch in ("#1", "#2"):
        s.join(a, ch); s.join(b, ch)
    s.join(c, "#3")
    neigh = s.remove_client(a)
    assert neigh == {b}
    assert not s.nick_in_use("ana")
    assert s.find_channel("#1").has(b) and not s.find_channel("#1").has(a)

def test_remove_client_apaga_canais_que_ficam_vazios():
    s = State(); a = mk(s, "ana"); s.join(a, "#x")
    s.remove_client(a)
    assert s.channels == {} and s.clients == {}

def test_remove_client_nao_registado_nao_falha():
    s = State(); c = Client(id=1)
    assert s.remove_client(c) == set()
