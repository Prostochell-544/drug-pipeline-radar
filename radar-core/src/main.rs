//! CLI `radar-core`: process | release | simulate | validate | score (+ служебные migrate, stats, schema).

use clap::{Parser, Subcommand};
use radar_core::db::{Db, MigrationOutcome, Severity};
use radar_core::contract;
use radar_core::scoring::{self, ScoringBatch, ScoringConfig};
use std::path::PathBuf;
use std::process::ExitCode;

#[derive(Parser)]
#[command(name = "radar-core", version, about = "Детерминированное ядро «Радара перспективных лекарственных молекул»")]
struct Cli {
    /// Путь к SQLite-БД
    #[arg(long, global = true, env = "RADAR_DB_PATH", default_value = "data/radar.db")]
    db: PathBuf,
    /// Файл конфигурации (TOML, секции [scoring.*] и [scope]); без него — значения по умолчанию
    #[arg(long, global = true, env = "RADAR_CONFIG")]
    config: Option<PathBuf>,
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
    /// Записать JSON Schema контрактов обмена (для Python) в каталог
    Schema {
        #[arg(long, default_value = "contracts/schema")]
        out: PathBuf,
    },
    /// Оценить кандидатов из JSON-файла (ScoringBatch); --json выдаёт ScoreReport
    Score {
        /// Входной файл, например contracts/fixtures/scoring_input.json
        #[arg(long)]
        input: PathBuf,
        #[arg(long)]
        json: bool,
    },
    /// Карточка препарата в формате заказчика: пересчёт пунктов 7–16 и сверка итогов (JSON CardInput)
    Card {
        /// Файл CardInput (JSON); «-» — стандартный ввод
        #[arg(long)]
        input: PathBuf,
        #[arg(long)]
        json: bool,
    },
    /// Обработать буфер staged_records: дедупликация, канонические записи, события (Этап 4)
    Process {
        /// Обработать только этот срез; по умолчанию — все PENDING
        #[arg(long)]
        snapshot: Option<String>,
        /// Отчёт в JSON
        #[arg(long)]
        json: bool,
    },
    /// Выпуск топ-кандидатов за период; --json выдаёт ReleaseReport (Этап 4)
    Release {
        /// Начало окна, YYYY-MM-DD
        #[arg(long)]
        from: String,
        /// Конец окна, YYYY-MM-DD
        #[arg(long)]
        to: String,
        /// Сколько кандидатов вывести
        #[arg(long, default_value_t = 5)]
        top: u32,
        #[arg(long)]
        json: bool,
    },
    /// Пересчёт фармакоэкономики; --json выдаёт SimulateReport (Этап 5)
    Simulate {
        /// scenario_id из таблицы assumptions
        #[arg(long, default_value = "BASE")]
        scenario: String,
        /// Цена за цикл для плательщика, ₽ (переопределяет допущение)
        #[arg(long)]
        price: Option<f64>,
        /// Доля назначений 0–1 (переопределяет допущение)
        #[arg(long)]
        share: Option<f64>,
        /// Год запуска (переопределяет допущение)
        #[arg(long)]
        launch_year: Option<i32>,
        /// Горизонт расчёта, лет (по умолчанию — из сценария)
        #[arg(long)]
        horizon: Option<u32>,
        #[arg(long)]
        json: bool,
    },
}

fn run(cli: Cli) -> Result<ExitCode, Box<dyn std::error::Error>> {
    match cli.command {
        Command::Migrate => {
            let mut db = Db::open(&cli.db)?;
            match db.migrate()? {
                MigrationOutcome::Applied(v) => println!("применены миграции {v:?}: {}", cli.db.display()),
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
        Command::Schema { out } => {
            std::fs::create_dir_all(&out)?;
            for (name, text) in contract::json_schemas() {
                let path = out.join(name);
                std::fs::write(&path, text)?;
                println!("записано: {}", path.display());
            }
            Ok(ExitCode::SUCCESS)
        }
        Command::Score { input, json } => {
            let cfg = match &cli.config {
                Some(path) => ScoringConfig::load(path)?,
                None => ScoringConfig::default(),
            };
            let text = std::fs::read_to_string(&input).map_err(|e| format!("{}: {e}", input.display()))?;
            let batch: ScoringBatch = serde_json::from_str(&text).map_err(|e| format!("{}: {e}", input.display()))?;
            let report = scoring::score_batch(&cfg, &batch)?;
            if json {
                println!("{}", serde_json::to_string_pretty(&report)?);
            } else {
                println!("Оценка {} ({})", input.display(), report.scoring_version);
                for (i, r) in report.results.iter().enumerate() {
                    let b = &r.breakdown;
                    let score = b.potential_score.map_or("нет данных".to_string(), |p| format!("{p:.1}"));
                    println!(
                        "{}. {} [{}]: PotentialScore {score}, DataConfidence {:.0}%, стоп-факторы {}, {} → {}",
                        i + 1, r.inn, r.modality, b.data_confidence, b.gate.status, b.tier, b.decision
                    );
                    for line in &b.log {
                        println!("     {line}");
                    }
                }
            }
            Ok(ExitCode::SUCCESS)
        }
        Command::Card { input, json } => {
            let text = if input.as_os_str() == "-" {
                let mut s = String::new();
                std::io::Read::read_to_string(&mut std::io::stdin(), &mut s)?;
                s
            } else {
                std::fs::read_to_string(&input)?
            };
            let card: radar_core::card::CardInput = serde_json::from_str(&text)?;
            let r = radar_core::card::compute(&card);
            if json {
                println!("{}", serde_json::to_string_pretty(&r)?);
            } else {
                println!("{} — {}", r.molecule, r.nosology);
                for s in &r.scenarios {
                    println!("  {:<12} пациентов {:>7.1}  упаковок {:>8.0}  пик {:>8.1} млн ₽", s.name, s.our_patients, s.packs_per_year, s.peak_sales_rub / 1e6);
                }
                for c in &r.checks {
                    println!("  [{}] {}: {}", c.status, c.item, c.message);
                }
                println!("  → {}: {}", r.decision, r.decision_reason);
            }
            Ok(ExitCode::SUCCESS)
        }
        Command::Process { snapshot, json } => {
            let mut db = Db::open(&cli.db)?;
            db.migrate()?;
            drop(db);
            let mut conn = rusqlite::Connection::open(&cli.db)?;
            conn.pragma_update(None, "foreign_keys", true)?;
            let r = radar_core::process::process(&mut conn, snapshot.as_deref())?;
            if json {
                println!("{}", serde_json::to_string_pretty(&r)?);
            } else {
                println!(
                    "обработано {} (отклонено {}): КИ {}, молекул новых {} / сопоставлено {}, событий {}, публикаций связано {} / без связи {}",
                    r.processed, r.rejected, r.trials_upserted, r.molecules_created, r.molecules_matched, r.events_created,
                    r.publications_linked, r.publications_unlinked
                );
                for c in &r.conflicts {
                    println!("  конфликт: {c}");
                }
            }
            Ok(ExitCode::SUCCESS)
        }
        Command::Release { from, to, top, json } => {
            let cfg = match &cli.config {
                Some(path) => ScoringConfig::load(path)?,
                None => ScoringConfig::default(),
            };
            let db = Db::open(&cli.db)?;
            let report = radar_core::release::release(db.conn(), &cfg, &from, &to, top)?;
            if json {
                println!("{}", serde_json::to_string_pretty(&report)?);
            } else {
                println!("Выпуск {} … {} ({}), кандидатов: {}", report.window.from, report.window.to, report.scoring_version, report.candidates.len());
                for c in &report.candidates {
                    let b = c.score_breakdown.as_ref();
                    println!(
                        "{:>2}. {:<28} {:>5.1}  {:<12} {:<7} данные {:>3.0}%  событий {}",
                        c.rank, c.inn, c.score, c.decision.as_str(), b.map(|b| b.tier.as_str()).unwrap_or("-"),
                        b.map(|b| b.data_confidence).unwrap_or(0.0), c.events.len()
                    );
                }
                for w in &report.warnings {
                    println!("  · {w}");
                }
            }
            Ok(ExitCode::SUCCESS)
        }
        Command::Simulate { scenario, price, share, launch_year, horizon, json } => {
            let db = Db::open(&cli.db)?;
            let ov = radar_core::pharmacoec::Overrides { price_rub: price, share, launch_year, horizon_years: horizon };
            let params = radar_core::pharmacoec::load_params(db.conn(), &scenario, &ov)?;
            let r = radar_core::pharmacoec::simulate(&params)?;
            if json {
                println!("{}", serde_json::to_string_pretty(&r)?);
            } else {
                println!("{} — {}", r.scenario_id, r.cohort_name);
                for f in &r.funnel {
                    println!("  {:<18} {:>10.1} пациентов{}", f.step, f.patients, f.rate.map(|x| format!("  (×{x:.3})")).unwrap_or_default());
                }
                println!("  {:>6} {:>9} {:>12} {:>18} {:>18}", "год", "старты", "пац.-мес.", "бюджет РФ, ₽", "выручка, ₽");
                for y in &r.years {
                    println!("  {:>6} {:>9.1} {:>12.1} {:>18.0} {:>18.0}", y.year, y.starts, y.patient_months, y.payer_budget_rub, y.company_revenue_rub);
                }
                println!("  итого: бюджет {:.0} ₽, выручка {:.0} ₽, LTV {:.0} ₽ → {}", r.totals.payer_budget_rub, r.totals.company_revenue_rub, r.totals.company_ltv_rub, r.decision);
                for s in &r.sensitivity {
                    println!("  порог {:<11} текущее {:>12.2} → {:?} ({} / {})", s.parameter, s.current, s.threshold, s.decision_below, s.decision_above);
                }
            }
            Ok(ExitCode::SUCCESS)
        }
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
