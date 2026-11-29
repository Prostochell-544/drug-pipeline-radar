//! CLI `radar-core`: process | release | simulate | validate (+ служебные migrate, stats).

use clap::{Parser, Subcommand};
use radar_core::db::{Db, MigrationOutcome, Severity};
use std::path::PathBuf;
use std::process::ExitCode;

#[derive(Parser)]
#[command(name = "radar-core", version, about = "Детерминированное ядро «Радара перспективных лекарственных молекул»")]
struct Cli {
    /// Путь к SQLite-БД
    #[arg(long, global = true, env = "RADAR_DB_PATH", default_value = "data/radar.db")]
    db: PathBuf,
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    /// Применить миграции к БД
    Migrate,
    /// Проверить БД на соответствие контракту данных
    Validate {
        /// Вывести отчёт в JSON
        #[arg(long)]
        json: bool,
    },
    /// Количество записей по таблицам
    Stats {
        #[arg(long)]
        json: bool,
    },
    /// Дедупликация и скоринг нового среза (Этап 4)
    Process {
        #[arg(trailing_var_arg = true, allow_hyphen_values = true)]
        args: Vec<String>,
    },
    /// Выпуск топ-кандидатов за период (Этап 4)
    Release {
        #[arg(trailing_var_arg = true, allow_hyphen_values = true)]
        args: Vec<String>,
    },
    /// Пересчёт фармакоэкономики (Этап 5)
    Simulate {
        #[arg(trailing_var_arg = true, allow_hyphen_values = true)]
        args: Vec<String>,
    },
}

fn not_yet(name: &str, stage: u8) -> ExitCode {
    eprintln!("radar-core {name}: команда будет реализована на Этапе {stage}");
    ExitCode::from(2)
}

fn run(cli: Cli) -> Result<ExitCode, Box<dyn std::error::Error>> {
    match cli.command {
        Command::Migrate => {
            let mut db = Db::open(&cli.db)?;
            match db.migrate()? {
                MigrationOutcome::Applied => println!("миграция 001 применена: {}", cli.db.display()),
                MigrationOutcome::AlreadyApplied => println!("схема актуальна: {}", cli.db.display()),
            }
            Ok(ExitCode::SUCCESS)
        }
        Command::Validate { json } => {
            if !cli.db.exists() {
                return Err(format!("БД не найдена: {}", cli.db.display()).into());
            }
            let db = Db::open(&cli.db)?;
            let rep = db.validate()?;
            if json {
                println!("{}", serde_json::to_string_pretty(&rep)?);
            } else {
                println!("Проверка {} (схема sha256 {}…)", cli.db.display(), &rep.schema_sha256[..12]);
                for (check, n) in &rep.checked {
                    println!("  {check:<28} проверено {n}");
                }
                for i in &rep.issues {
                    let tag = match i.severity {
                        Severity::Error => "ОШИБКА",
                        Severity::Warning => "предупр.",
                    };
                    println!("  [{tag}] {} {}: {}", i.check, i.entity, i.message);
                }
                println!("Итог: ошибок {}, предупреждений {}", rep.errors(), rep.warnings());
            }
            Ok(if rep.is_ok() { ExitCode::SUCCESS } else { ExitCode::FAILURE })
        }
        Command::Stats { json } => {
            if !cli.db.exists() {
                return Err(format!("БД не найдена: {}", cli.db.display()).into());
            }
            let db = Db::open(&cli.db)?;
            let counts = db.table_counts()?;
            if json {
                let map: serde_json::Map<String, serde_json::Value> =
                    counts.iter().map(|(t, n)| (t.to_string(), (*n).into())).collect();
                println!("{}", serde_json::to_string_pretty(&map)?);
            } else {
                for (t, n) in counts {
                    println!("{t:<28} {n:>6}");
                }
            }
            Ok(ExitCode::SUCCESS)
        }
        Command::Process { .. } => Ok(not_yet("process", 4)),
        Command::Release { .. } => Ok(not_yet("release", 4)),
        Command::Simulate { .. } => Ok(not_yet("simulate", 5)),
    }
}

fn main() -> ExitCode {
    match run(Cli::parse()) {
        Ok(code) => code,
        Err(e) => {
            eprintln!("ошибка: {e}");
            ExitCode::FAILURE
        }
    }
}
