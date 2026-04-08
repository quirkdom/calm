from pathlib import Path
from unittest.mock import MagicMock, patch

import calm.cli


@patch("subprocess.Popen")
def test_copy_to_clipboard(mock_popen):
    mock_process = MagicMock()
    mock_process.returncode = 0
    mock_process.communicate.return_value = (b"", b"")
    mock_popen.return_value = mock_process

    command_text = "test command"
    result = calm.cli.copy_to_clipboard(command_text)
    assert result is True

    mock_popen.assert_called_once()
    args, _ = mock_popen.call_args
    assert args[0] == ["pbcopy"]

    mock_process.communicate.assert_called_once_with(input=command_text.encode("utf-8"))


@patch("subprocess.run")
def test_edit_command_success(mock_run):
    mock_run.return_value = MagicMock(returncode=0)

    # We need to mock Path.read_text to return the "edited" command
    with patch("calm.cli.Path.read_text") as mock_read:
        mock_read.return_value = "edited command"
        result = calm.cli.edit_command("original command")
        assert result == "edited command"


@patch("subprocess.run")
def test_edit_command_failure(mock_run):
    mock_run.return_value = MagicMock(returncode=1)
    result = calm.cli.edit_command("original command")
    assert result is None


@patch("subprocess.Popen")
def test_start_calmd_unmanaged_logs_to_library_logs(
    mock_popen, monkeypatch, tmp_path: Path
):
    monkeypatch.setattr(calm.cli, "find_homebrew_service", lambda: None)
    monkeypatch.setattr(calm.cli, "find_custom_service", lambda: None)
    monkeypatch.setattr(calm.cli, "LOG_DIR", tmp_path / "Logs" / "calmd")

    calm.cli.start_calmd(skip_warmup=True)

    mock_popen.assert_called_once()
    _, kwargs = mock_popen.call_args
    assert kwargs["stdin"] is calm.cli.subprocess.DEVNULL
    assert (
        Path(kwargs["stdout"].name) == tmp_path / "Logs" / "calmd" / "calmd.stdout.log"
    )
    assert (
        Path(kwargs["stderr"].name) == tmp_path / "Logs" / "calmd" / "calmd.stderr.log"
    )
    assert kwargs["stdout"].mode == "ab"
    assert kwargs["stderr"].mode == "ab"
