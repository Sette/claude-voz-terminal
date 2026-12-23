"""Testes do fala.py sem áudio: python3 -m unittest -v"""

import unittest
from unittest import mock

import fala


class Falavel(unittest.TestCase):
    def test_tira_markdown(self):
        md = "## Pronto\n\nOs **testes** passaram em `src/cli/voz.ts`, veja [o PR](https://x.y/1)."
        self.assertEqual(
            fala.falavel(md), "Pronto. Os testes passaram em voz.ts, veja o PR."
        )

    def test_listas_viram_frases(self):
        self.assertEqual(fala.falavel("- primeiro item\n- segundo item"), "primeiro item. segundo item.")
        self.assertEqual(fala.falavel("1. um\n2) dois"), "um. dois.")

    def test_codigo_e_tabela_nao_sao_lidos(self):
        md = "Mudei a função:\n```ts\nconst x = 1;\n```\n| a | b |\n|---|---|\n| 1 | 2 |\nFeito."
        self.assertEqual(fala.falavel(md), "Mudei a função: Feito.")

    def test_so_codigo(self):
        self.assertEqual(fala.falavel("```py\nprint(1)\n```"), fala.CODE_ONLY)
        self.assertEqual(fala.falavel(""), "")

    def test_url_simbolos_e_emoji(self):
        self.assertEqual(fala.falavel("Abra https://a.b/c → ok ✅"), "Abra o link ok.")

    def test_encurta_na_frase(self):
        texto = " ".join(f"Frase número {i} do texto." for i in range(100))
        out = fala.falavel(texto, limite=80)
        self.assertTrue(out.endswith(fala.TAIL))
        corpo = out.removesuffix(fala.TAIL).strip()
        self.assertLessEqual(len(corpo), 80)
        self.assertTrue(corpo.endswith("."))

    def test_frase_unica_enorme(self):
        out = fala.falavel("palavra " * 200, limite=50)
        self.assertIn("…", out)
        self.assertTrue(out.endswith(fala.TAIL))


class Hook(unittest.TestCase):
    def setUp(self):
        self.falou = []
        self.parou = 0
        p1 = mock.patch.object(fala, "falar_em_segundo_plano", self.falou.append)
        p2 = mock.patch.object(fala, "stop", self._stop)
        p1.start()
        p2.start()
        self.addCleanup(mock.patch.stopall)

    def _stop(self):
        self.parou += 1

    def test_stop_fala_a_resposta(self):
        fala.hook({"hook_event_name": "Stop", "last_assistant_message": "**Pronto.**"})
        self.assertEqual(self.falou, ["Pronto."])

    def test_prompt_novo_corta_a_fala(self):
        fala.hook({"hook_event_name": "UserPromptSubmit", "prompt": "oi"})
        self.assertEqual((self.parou, self.falou), (1, []))

    def test_permissao(self):
        fala.hook(
            {
                "hook_event_name": "Notification",
                "notification_type": "permission_prompt",
                "message": "Claude needs your permission to use Bash",
            }
        )
        self.assertEqual(self.falou, ["Preciso da sua permissão para usar Bash."])

    def test_ocioso_fica_mudo(self):
        fala.hook(
            {
                "hook_event_name": "Notification",
                "notification_type": "idle_prompt",
                "message": "Claude is waiting for your input",
            }
        )
        self.assertEqual(self.falou, [])

    def test_json_quebrado_nao_derruba(self):
        with mock.patch("sys.stdin") as stdin, mock.patch("sys.stderr"):
            stdin.read.return_value = "{"
            self.assertEqual(fala.main(["hook"]), 0)


if __name__ == "__main__":
    unittest.main()
