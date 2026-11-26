from heisenbug.config import Settings


def test_defaults_are_local_and_safe():
    s = Settings(_env_file=None)
    assert s.ollama_host.startswith("http://localhost")
    assert s.max_parallel_experiments <= 4
    assert s.app_db_path.name == "app.db"


def test_groq_key_is_hidden(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_fake_for_test")
    s = Settings(_env_file=None)
    assert s.llm_provider == "groq"
    assert s.groq_api_key.get_secret_value() == "gsk_fake_for_test"
    assert "gsk_fake_for_test" not in repr(s)  # never printed by accident


def test_env_override(monkeypatch):
    monkeypatch.setenv("HB_MODEL", "llama3.1:8b")
    monkeypatch.setenv("HB_SANDBOX_CPUS", "1.5")
    s = Settings(_env_file=None)
    assert s.model == "llama3.1:8b"
    assert s.sandbox_cpus == 1.5
