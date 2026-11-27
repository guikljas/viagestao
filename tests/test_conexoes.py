"""Regressões do reaproveitamento de leituras e isolamento entre requisições."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import database as db


class EscopoLeituraTests(unittest.TestCase):
    def setUp(self):
        self.pasta = tempfile.TemporaryDirectory()
        self.addCleanup(self.pasta.cleanup)
        caminho = str(Path(self.pasta.name) / "teste.db")
        self.patches = (patch.object(db, "DB_PATH", caminho),
                        patch.object(db, "USANDO_POSTGRES", False))
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        with closing(sqlite3.connect(caminho)) as conexao:
            conexao.execute("CREATE TABLE valores (id INTEGER PRIMARY KEY, valor INTEGER)")
            conexao.execute("INSERT INTO valores VALUES (1, 10)")
            conexao.commit()

    def test_reutiliza_leituras_e_fecha_ao_terminar(self):
        with patch.object(db, "conectar", wraps=db.conectar) as abrir:
            with db.escopo_leitura():
                self.assertEqual(db._one("SELECT valor FROM valores")["valor"], 10)
                self.assertEqual(db._one("SELECT valor FROM valores")["valor"], 10)
                conexao = db._leituras_atuais.get()["conexao"]
            self.assertEqual(abrir.call_count, 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            conexao.execute("SELECT 1")
        self.assertIsNone(db._leituras_atuais.get())

    def test_excecao_libera_conexao_e_proximo_acesso_funciona(self):
        with self.assertRaises(sqlite3.OperationalError):
            with db.escopo_leitura():
                db._rows("SELECT * FROM tabela_inexistente")
        self.assertIsNone(db._leituras_atuais.get())
        with db.escopo_leitura():
            self.assertEqual(db._one("SELECT valor FROM valores")["valor"], 10)

    def test_sem_consulta_nao_abre_conexao(self):
        with patch.object(db, "conectar", wraps=db.conectar) as abrir:
            with db.escopo_leitura():
                pass
            abrir.assert_not_called()

    def test_escrita_confirmada_fica_visivel_na_mesma_requisicao(self):
        with db.escopo_leitura():
            self.assertEqual(db._one("SELECT valor FROM valores")["valor"], 10)
            gravacao = db.conectar()
            try:
                gravacao.execute("UPDATE valores SET valor=20")
                gravacao.commit()
            finally:
                gravacao.close()
            self.assertEqual(db._one("SELECT valor FROM valores")["valor"], 20)

    def test_requisicoes_em_paralelo_nao_compartilham_conexao(self):
        barreira = Barrier(2)

        def acessar():
            with db.escopo_leitura():
                db._one("SELECT valor FROM valores")
                conexao = db._leituras_atuais.get()["conexao"]
                barreira.wait(timeout=5)
                self.assertEqual(db._one("SELECT valor FROM valores")["valor"], 10)
                return conexao

        with ThreadPoolExecutor(max_workers=2) as executor:
            conexoes = list(executor.map(lambda _: acessar(), range(2)))
        self.assertIsNot(conexoes[0], conexoes[1])
        self.assertIsNone(db._leituras_atuais.get())

    def test_postgres_libera_transacao_entre_consultas(self):
        from unittest.mock import MagicMock

        conexao = MagicMock()
        conexao.execute.return_value.fetchall.return_value = [{"valor": 10}]
        with patch.object(db, "USANDO_POSTGRES", True):
            with patch.object(db, "conectar", return_value=conexao) as abrir:
                with db.escopo_leitura():
                    db._rows("SELECT 10 AS valor")
                    db._rows("SELECT 10 AS valor")
                    self.assertTrue(conexao.raw.autocommit)
                    conexao.close.assert_not_called()
                abrir.assert_called_once()
                conexao.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
