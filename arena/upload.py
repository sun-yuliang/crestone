"""Stop large multipart uploads before Django fills the temporary volume."""

from django.core.files.uploadhandler import StopUpload, TemporaryFileUploadHandler

from worker.unpack import MAX_UPLOAD


class PackageUploadHandler(TemporaryFileUploadHandler):
    def receive_data_chunk(self, raw_data, start):
        if start + len(raw_data) > MAX_UPLOAD:
            raise StopUpload()
        return super().receive_data_chunk(raw_data, start)
