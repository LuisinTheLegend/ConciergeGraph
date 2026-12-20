"""
tests/test_concurrency_stress.py — SDD-SURVIVAL-02

Suíte de Testes de Estresse Transacional Massivo.

Simula cenário real de múltiplos subagentes escrevendo simultaneamente
logs de trajetória no SQLite WAL via SerializedWriteQueue.

Asserções validadas:
  1. Zero erros ou travamentos de banco ("database is locked")
  2. SQLite WAL permaneceu livre de locks em 100% das escritas
  3. Contagem final de registros = 500 (integridade física total)
"""

import unittest
import os
import tempfile
import threading

from core.database import ConciergeDatabaseManager


class TestConcurrencyAndDelta(unittest.TestCase):
    def setUp(self):
        # Cria banco físico temporário (WAL necessita de arquivo real)
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")

        # Conecta o gerenciador do banco à fila serializada canônica (storage/connection.py)
        self.db_manager = ConciergeDatabaseManager(self.db_path)

        # Cria explicitamente a tabela test_log necessária exclusivamente para este teste de estresse
        success, err = self.db_manager.write_query(
            "CREATE TABLE IF NOT EXISTS test_log ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "thread_name TEXT, "
            "val INTEGER"
            ");"
        )
        self.assertTrue(success, f"Falha ao criar test_log para o teste de estresse: {err}")

    def tearDown(self):
        # Encerra graciosamente a ConnectionManager e a thread da fila
        self.db_manager.close()

        os.close(self.db_fd)
        try:
            os.unlink(self.db_path)
            # Limpa arquivos auxiliares WAL/SHM que o SQLite pode criar
            for ext in ("-wal", "-shm"):
                wal_path = self.db_path + ext
                if os.path.exists(wal_path):
                    os.unlink(wal_path)
        except OSError:
            pass

    def test_massive_concurrent_writes_should_never_lock_db(self):
        """
        Garante que sob estresse de dezenas de threads de agentes gravando logs,
        o SQLite WAL nunca trave por contenção (database is locked).

        10 threads × 50 escritas = 500 inserções concorrentes.
        """
        num_threads = 10
        writes_per_thread = 50
        errors = []

        def worker(thread_idx):
            for i in range(writes_per_thread):
                success, result = self.db_manager.write_query(
                    "INSERT INTO test_log (thread_name, val) VALUES (?, ?);",
                    (f"Thread-{thread_idx}", i),
                )
                if not success:
                    errors.append(result)

        # Dispara 10 threads (subagentes) executando inserções paralelas em massa
        threads = []
        for i in range(num_threads):
            t = threading.Thread(target=worker, args=(i,))
            threads.append(t)
            t.start()

        for t in threads:
            t.join()

        # Asserção 1: Zero erros de concorrência
        self.assertEqual(
            len(errors),
            0,
            f"Ocorreram erros de concorrência ou travas de banco: {errors}",
        )

        # Asserção 2: Integridade transacional — todas as 500 linhas gravadas
        rows = self.db_manager.read_query("SELECT COUNT(*) FROM test_log;")
        self.assertEqual(
            rows[0][0],
            num_threads * writes_per_thread,
            "Nem todas as inserções concorrentes foram salvas.",
        )




if __name__ == "__main__":
    unittest.main()
