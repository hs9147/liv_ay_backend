import pytest
from app.services.image_gen_service import _sync_write_file, _sync_read_file
import tempfile
import os

def test_sync_write_and_read():
    with tempfile.TemporaryDirectory() as tmpdir:
        file_path = os.path.join(tmpdir, "test.bin")
        test_data = b"Hello, World!"

        _sync_write_file(file_path, test_data)
        assert os.path.exists(file_path)

        read_data = _sync_read_file(file_path)
        assert read_data == test_data
