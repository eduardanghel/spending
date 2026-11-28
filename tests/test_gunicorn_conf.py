from pathlib import Path


def test_gunicorn_control_socket_is_disabled() -> None:
    path = Path(__file__).resolve().parent.parent / "gunicorn.conf.py"
    namespace: dict[str, object] = {"__file__": str(path)}
    exec(compile(path.read_text(), str(path), "exec"), namespace)  # noqa: S102
    assert namespace["control_socket_disable"] is True
