"""jRCT (Япония): публичного API нет — заготовка со статусом NOT_IMPLEMENTED."""
from ._stub import RegistryStub


class JrctAdapter(RegistryStub):
    source_name = "jrct"
    reason = ("jRCT не предоставляет открытого API; поиск на jrct.niph.go.jp — веб-форма. "
              "Японские КИ в прототипе — через ClinicalTrials.gov (центры в Японии) и номера jRCT в PubMed.")
