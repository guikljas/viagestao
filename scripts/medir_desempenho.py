"""Mede telas em uma cópia temporária do SQLite local, sem alterar os dados.

Execute: python scripts/medir_desempenho.py --repeticoes 3
O tempo é local: não representa a latência da Vercel ou do Neon.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import statistics
import sys
import tempfile
import time

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ))
os.environ["DATABASE_URL"] = ""

import database as db


def medir(repeticoes):
    with tempfile.TemporaryDirectory(prefix="viagestao-benchmark-") as pasta:
        copia = Path(pasta) / "despesas.db"
        shutil.copy2(db.DB_PATH, copia)
        db.DB_PATH = str(copia)
        import web

        usuario = db._one("SELECT * FROM usuarios ORDER BY id LIMIT 1")
        empresas = db.listar_empresas(usuario["id"])
        conectar_original = db.conectar
        contagem = {"conexoes": 0, "consultas": 0}

        class ConexaoContada:
            def __init__(self, conexao):
                self.conexao = conexao

            def execute(self, *args, **kwargs):
                contagem["consultas"] += 1
                return self.conexao.execute(*args, **kwargs)

            def __getattr__(self, chave):
                return getattr(self.conexao, chave)

        def conectar_contado():
            contagem["conexoes"] += 1
            return ConexaoContada(conectar_original())

        db.conectar = conectar_contado
        resultados = []
        rotas = (
            "/", "/despesas", "/cargas", "/consultar-viagens",
            "/relatorio-mensal?ano=2026&mes=8&pagina=1",
            "/relatorio-mensal?ano=2026&mes=8&pagina=2",
            "/relatorio-mensal?ano=2026&mes=8&pagina=3",
            "/rentabilidade?inicio=2026-08-01&fim=2026-08-31",
        )
        try:
            for empresa in empresas:
                cliente = web.app.test_client()
                with cliente.session_transaction() as sessao:
                    sessao.update(user_id=usuario["id"], nome=usuario["nome"],
                                  perfil=usuario["perfil"], empresa_id=empresa["id"])
                for rota in rotas:
                    cliente.get(rota)  # Aquece a compilação dos templates.
                    tempos = []
                    for _ in range(repeticoes):
                        contagem.update(conexoes=0, consultas=0)
                        inicio = time.perf_counter()
                        resposta = cliente.get(rota)
                        tempos.append((time.perf_counter() - inicio) * 1000)
                        if resposta.status_code != 200:
                            raise RuntimeError(f"{empresa['nome']} {rota}: HTTP {resposta.status_code}")
                    resultados.append({
                        "empresa": empresa["nome"], "rota": rota,
                        "mediana_ms": round(statistics.median(tempos), 2),
                        **contagem,
                        "html_sha256": hashlib.sha256(resposta.data).hexdigest(),
                    })
        finally:
            db.conectar = conectar_original
        return resultados


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeticoes", type=int, default=3)
    args = parser.parse_args()
    print(json.dumps(medir(max(1, args.repeticoes)), ensure_ascii=False, indent=2))
