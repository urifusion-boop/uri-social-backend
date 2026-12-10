import subprocess


def test_draft_metadata_records_the_real_model_not_a_hard_coded_name():
    out = subprocess.run(["git", "grep", "-nE", r"'model_used': '[^']+'", "--", "app/*.py"],
                         capture_output=True, text=True).stdout
    assert out == ""


def test_embedding_request_carries_no_unused_model_name():
    from app.domain.models.chat_model import EmbeddingModel
    assert set(EmbeddingModel.model_fields) == {"input"}
