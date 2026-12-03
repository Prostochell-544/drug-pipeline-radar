//! `radar-core` — детерминированное ядро «Радара перспективных лекарственных молекул».
//!
//! Модули:
//! * [`models`] — строгие типы контракта данных (Этап 1);
//! * [`contract`] — контракты обмена с Python: StagedRecord, ReleaseReport, SimulateReport;
//! * [`db`] — SQLite: миграции, запись/чтение, валидация (Этап 1);
//! * [`dedup`] — сшивка молекул между реестрами США/Японии/Китая (Этап 4);
//! * [`scoring`] — прозрачный скоринг с логом причин (Этап 4);
//! * [`pharmacoec`] — когортно-помесячная модель, CER/ICER, LTV (Этап 5);
//! * [`process`] — буфер staged_records → канонические таблицы и события;
//! * [`release`] — выпуск топ-кандидатов за окно с полной раскладкой оценки.

pub mod card;
pub mod contract;
pub mod db;
pub mod dedup;
pub mod models;
pub mod pharmacoec;
pub mod process;
pub mod release;
pub mod scoring;
