import pytest
from server.parser import (parse_line, format_message, to_wire, LineBuffer,
                           ParseError, BufferOverflow, Message)


# ---------------------------------------------------------------- parse_line
def test_comando_simples():
    m = parse_line("PING")
    assert (m.prefix, m.command, m.params) == (None, "PING", [])

def test_comando_em_minusculas_normaliza():
    assert parse_line("nick ana").command == "NICK"

def test_com_prefixo():
    m = parse_line(":ana!ana@host PRIVMSG #redes :Olá a todos")
    assert m.prefix == "ana!ana@host"
    assert m.command == "PRIVMSG"
    assert m.params == ["#redes", "Olá a todos"]

def test_user_com_realname():
    m = parse_line("USER ana 0 * :Ana Silva")
    assert m.params == ["ana", "0", "*", "Ana Silva"]

def test_trailing_pode_conter_dois_pontos():
    m = parse_line("PRIVMSG #a :hora: 10:30 :)")
    assert m.params == ["#a", "hora: 10:30 :)"]

def test_trailing_vazio():
    assert parse_line("TOPIC #a :").params == ["#a", ""]

def test_dois_pontos_a_meio_de_param_normal():
    assert parse_line("MODE #a +k a:b").params == ["#a", "+k", "a:b"]

def test_espacos_repetidos():
    assert parse_line("JOIN    #a   #b").params == ["#a", "#b"]

def test_trailing_preserva_espacos_internos():
    assert parse_line("PRIVMSG #a :a   b ").params == ["#a", "a   b "]

def test_tags_ircv3_ignoradas():
    m = parse_line("@time=2026-12-01T10:00:00Z :ana PRIVMSG #a :oi")
    assert m.prefix == "ana" and m.command == "PRIVMSG"

def test_crlf_no_fim_e_tolerado():
    assert parse_line("NICK ana\r\n").params == ["ana"]

def test_numerico():
    m = parse_line(":srv 433 * ana :Nickname is already in use")
    assert m.command == "433" and m.params[-1] == "Nickname is already in use"

@pytest.mark.parametrize("bad", ["", "   ", ":", ":prefixo", ":prefixo   ", "@so=tags"])
def test_linhas_invalidas(bad):
    with pytest.raises(ParseError):
        parse_line(bad)

def test_excesso_de_params_e_cortado():
    m = parse_line("X " + " ".join(str(i) for i in range(30)))
    assert len(m.params) == 15


# ------------------------------------------------------------- format_message
def test_format_basico():
    assert format_message("PRIVMSG", "#a", "olá mundo", prefix="ana!a@h") == \
        ":ana!a@h PRIVMSG #a :olá mundo"

def test_format_ultimo_sem_espacos_sem_dois_pontos():
    assert format_message("JOIN", "#a") == "JOIN #a"

def test_format_ultimo_vazio_ou_com_dois_pontos():
    assert format_message("TOPIC", "#a", "") == "TOPIC #a :"
    assert format_message("PRIVMSG", "#a", ":)") == "PRIVMSG #a ::)"

def test_format_param_intermedio_com_espaco_falha():
    with pytest.raises(ValueError):
        format_message("X", "a b", "c")

def test_format_rejeita_quebra_de_linha():
    with pytest.raises(ValueError):
        format_message("PRIVMSG", "#a", "olá\r\nQUIT")   # injeção de comandos

def test_roundtrip():
    original = ":ana!a@h PRIVMSG #redes :texto com: dois pontos"
    assert str(parse_line(original)) == original

def test_to_wire_trunca_a_512_com_crlf():
    w = to_wire("PRIVMSG #a :" + "x" * 1000)
    assert len(w) == 512 and w.endswith(b"\r\n")

def test_to_wire_nao_corta_utf8_a_meio():
    w = to_wire("PRIVMSG #a :" + "á" * 400)      # 2 bytes por carácter
    w.decode("utf-8")                            # não pode levantar erro
    assert len(w) <= 512


# ----------------------------------------------------------------- LineBuffer
def test_buffer_linha_completa():
    assert LineBuffer().feed(b"NICK ana\r\n") == [b"NICK ana"]

def test_buffer_varias_linhas_num_segmento():
    assert LineBuffer().feed(b"NICK ana\r\nUSER a 0 * :A\r\n") == [b"NICK ana", b"USER a 0 * :A"]

def test_buffer_linha_partida_em_pedacos():
    b = LineBuffer()
    assert b.feed(b"PRIV") == []
    assert b.feed(b"MSG #a :ol") == []
    assert b.pending > 0
    assert b.feed(b"\xc3\xa1\r\n") == ["PRIVMSG #a :olá".encode()]
    assert b.pending == 0

def test_buffer_crlf_partido_entre_segmentos():
    b = LineBuffer()
    assert b.feed(b"PING x\r") == []
    assert b.feed(b"\nPING y\r\n") == [b"PING x", b"PING y"]

def test_buffer_so_lf():
    assert LineBuffer().feed(b"NICK ana\n") == [b"NICK ana"]

def test_buffer_ignora_linhas_vazias():
    assert LineBuffer().feed(b"\r\n\r\nPING\r\n\n") == [b"PING"]

def test_buffer_trunca_linha_longa():
    b = LineBuffer()
    out = b.feed(b"PRIVMSG #a :" + b"x" * 2000 + b"\r\n")
    assert len(out) == 1 and len(out[0]) == 510 and b.truncated == 1

def test_buffer_overflow_sem_fim_de_linha():
    with pytest.raises(BufferOverflow):
        LineBuffer(max_pending=100).feed(b"x" * 200)

def test_buffer_byte_a_byte():
    b, got = LineBuffer(), []
    for byte in b"NICK ana\r\nJOIN #a\r\n":
        got += b.feed(bytes([byte]))
    assert got == [b"NICK ana", b"JOIN #a"]

def test_format_trailing_forcado():
    assert format_message("PRIVMSG", "#a", "psst", trailing=True) == "PRIVMSG #a :psst"
