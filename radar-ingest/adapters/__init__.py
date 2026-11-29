"""Независимые адаптеры реестров (Этап 2).

Планируемый состав: ``ctgov`` (ClinicalTrials.gov API v2), ``openfda`` (Drugs@FDA,
события регистрации), ``pubmed`` (E-utilities), ``jrct`` (Япония), ``chictr`` и
``cde`` (Китай), ``grls`` (РФ).

Общий контракт каждого адаптера:
* HTTP только через ``httpx`` с ``trust_env=True`` (``HTTP_PROXY``/``HTTPS_PROXY``/``NO_PROXY``)
  и ``verify`` = ``SSL_CERT_FILE`` / ``REQUESTS_CA_BUNDLE`` при их наличии;
* сырой ответ сохраняется без изменений в ``data/snapshots/<date>/<source>/``
  и в ``raw_records`` с тремя датами и прямым ``source_url``;
* режим ``offline`` читает только уже сохранённые срезы.
"""
