import pathlib
p = pathlib.Path('/usr/local/lib/python3.11/site-packages/chromadb/telemetry/product/posthog.py')
p.write_text('''
from overrides import override
from chromadb.telemetry.product import ProductTelemetryClient, ProductTelemetryEvent
class Posthog(ProductTelemetryClient):
    @override
    def capture(self, event: ProductTelemetryEvent, **kwargs) -> None:
        pass
''')
print('patched posthog.py')
