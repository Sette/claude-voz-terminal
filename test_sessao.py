"""Testes do sessao.py e dos marcadores do fala.py, sem microfone: python3 -m unittest -v"""

import array
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fala
import sessao


def tom(amp: float, quadros: int) -> list[bytes]:
    """Quadros de 30 ms de um seno de 220 Hz com a amplitude (RMS ≈ amp/√2) dada."""
    out = []
    for q in range(quadros):
        a = array.array("h", (int(amp * 32767 * math.sin(2 * math.pi * 220 * (q * 480 + i) / 16000)) for i in range(480)))
        out.append(a.tobytes())
    return out


class VadTest(unittest.TestCase):
    def rodar(self, quadros):
        vad = sessao.Vad(pausa=0.3)
        return [p for q in quadros if (p := vad.quadro(q)) is not None]

    def test_fala_entre_silencios_vira_um_trecho(self):
        falas = self.rodar(tom(0.001, 30) + tom(0.05, 40) + tom(0.001, 20))
        self.assertEqual(len(falas), 1)
        seg = len(falas[0]) / 2 / 16000
        self.assertGreater(seg, 1.2)  # 1,2 s de voz + o áudio de antes e o silêncio do fim
        self.assertLess(seg, 2.0)

    def test_estalo_curto_e_silencio_sao_ignorados(self):
        self.assertEqual(self.rodar(tom(0.001, 30) + tom(0.2, 2) + tom(0.001, 30)), [])
        self.assertEqual(self.rodar(tom(0.001, 30) + tom(0.05, 6) + tom(0.001, 30)), [])  # 0,18 s

    def test_ruido_de_fundo_sobe_o_limiar(self):
        vad = sessao.Vad()
        for q in tom(0.012, 200):  # ventilador constante, acima do limiar mínimo
            vad.quadro(q)
        self.assertGreater(vad.limiar(), 0.02)

    def test_duas_falas_separadas_pela_pausa(self):
        q = tom(0.001, 20) + tom(0.05, 20) + tom(0.001, 15) + tom(0.05, 20) + tom(0.001, 15)
        self.assertEqual(len(self.rodar(q)), 2)


class TextoTest(unittest.TestCase):
    def test_classificar(self):
        self.assertEqual(sessao.classificar("Rode os testes, por favor."), "mensagem")
        self.assertEqual(sessao.classificar("Para."), "parar")
        self.assertEqual(sessao.classificar("pare aí"), "parar")
        self.assertEqual(sessao.classificar("Cancela isso!"), "parar")
        self.assertEqual(sessao.classificar("Para de usar o mock no teste."), "mensagem")
        self.assertEqual(sessao.classificar("E aí."), "vazio")
        self.assertEqual(sessao.classificar("Obrigado."), "vazio")
        self.assertEqual(sessao.classificar(" ... "), "vazio")

    def test_colar_usa_colagem_e_tira_controles(self):
        self.assertEqual(sessao.colar("/clear\x1b[2J\nagora"), b"\x1b[200~/clear[2J agora\x1b[201~")


class ModoTest(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp())
        p = mock.patch.multiple(sessao, CONFIG=d, MODO_FILE=d / "modo")
        p.start()
        self.addCleanup(p.stop)

    def test_padrao_e_alternar(self):
        self.assertEqual(sessao.ler_modo(), "apertar")
        self.assertEqual(sessao.gravar_modo("alternar"), "falar")
        self.assertEqual(sessao.ler_modo(), "falar")
        self.assertEqual(sessao.gravar_modo("alternar"), "apertar")
        with self.assertRaises(SystemExit):
            sessao.gravar_modo("sempre")

    def test_arquivo_estranho_volta_ao_padrao(self):
        sessao.MODO_FILE.write_text("ligado")
        self.assertEqual(sessao.ler_modo(), "apertar")


class MarcadorTest(unittest.TestCase):
    def setUp(self):
        self.run = Path(tempfile.mkdtemp())
        p = mock.patch.dict(os.environ, {"CLAUDE_FALA_RUN": str(self.run)})
        p.start()
        self.addCleanup(p.stop)

    def marcas(self):
        return sorted(f.name for f in self.run.glob("aprovacao-*"))

    def ev(self, nome, tool="Bash", cmd="npm test"):
        return {"hook_event_name": nome, "tool_name": tool, "tool_input": {"command": cmd}}

    def test_permissao_marca_e_a_mesma_ferramenta_desmarca(self):
        fala.marcar_aprovacao(self.ev("PermissionRequest"))
        self.assertEqual(len(self.marcas()), 1)
        fala.marcar_aprovacao(self.ev("PostToolUse", "Read", "x"))  # outra ferramenta em paralelo
        self.assertEqual(len(self.marcas()), 1)
        fala.marcar_aprovacao(self.ev("PostToolUse"))
        self.assertEqual(self.marcas(), [])

    def test_dialogos_e_fim_do_turno(self):
        fala.marcar_aprovacao(self.ev("PreToolUse", "AskUserQuestion", "?"))
        fala.marcar_aprovacao(self.ev("PreToolUse", "Bash", "ls"))  # Bash sem permissão: não marca
        fala.marcar_aprovacao(self.ev("PermissionRequest", "Edit", "a"))
        self.assertEqual(len(self.marcas()), 2)
        fala.marcar_aprovacao({"hook_event_name": "Stop"})
        self.assertEqual(self.marcas(), [])

    def test_fora_do_claude_fala_nao_faz_nada(self):
        with mock.patch.dict(os.environ, {"CLAUDE_FALA_RUN": ""}):
            fala.marcar_aprovacao(self.ev("PermissionRequest"))
        self.assertEqual(self.marcas(), [])


class EntregaTest(unittest.TestCase):
    def setUp(self):
        self.s = sessao.Sessao.__new__(sessao.Sessao)
        self.s.run = Path(tempfile.mkdtemp())
        self.s.pendentes = sessao.deque(maxlen=3)
        self.escrito = []
        self.s.escrever = self.escrito.append
        for alvo, fake in (("dizer", lambda t: None), ("time", mock.Mock()), ("subprocess", mock.Mock())):
            p = mock.patch.object(sessao, alvo, fake)
            p.start()
            self.addCleanup(p.stop)

    def test_mensagem_cola_e_da_enter(self):
        self.s.entregar("Rode os testes.")
        self.assertEqual(self.escrito, [sessao.colar("Rode os testes."), b"\r"])

    def test_com_aprovacao_na_tela_espera(self):
        (self.s.run / "aprovacao-x").touch()
        self.s.entregar("sim pode")
        self.assertEqual(self.escrito, [])
        self.s.esvaziar()
        self.assertEqual(self.escrito, [])
        (self.s.run / "aprovacao-x").unlink()
        self.s.esvaziar()
        self.assertEqual(self.escrito, [sessao.colar("sim pode"), b"\r"])

    def test_parar_manda_esc_e_fecha_a_caixa(self):
        (self.s.run / "aprovacao-x").touch()
        self.s.pendentes.append("algo")
        self.s.entregar("Para!")
        self.assertEqual(self.escrito, [b"\x1b"])
        self.assertFalse(self.s.aprovando())
        self.assertFalse(self.s.pendentes)


if __name__ == "__main__":
    unittest.main()
