"""ChiCTR / CDE (Китай): публичного API нет — заготовка со статусом NOT_IMPLEMENTED."""
from ._stub import RegistryStub


class ChiCTRAdapter(RegistryStub):
    source_name = "chictr"
    reason = ("ChiCTR не предоставляет открытого API, сайт защищён от автоматического сбора. "
              "Китайские КИ в прототипе — через ClinicalTrials.gov (центры в Китае) и номера ChiCTR в PubMed.")


class CdeAdapter(RegistryStub):
    source_name = "cde"
    reason = ("Реестр CDE (chinadrugtrials.org.cn) не предоставляет открытого API; "
              "регистрационные события NMPA вносятся вручную через импорт файла.")
