//! Tags belong to saved meetings. A separate table avoids rewriting a transcript
//! or overwriting options concurrently updated by the desktop owner.
use crate::{error::CliError, paths::casefold, store::SessionStore};
use rusqlite::{Connection, OpenFlags, OptionalExtension, TransactionBehavior, params};
use serde_json::{Value, json};
use std::time::Duration;

pub const HELP: &str = "jardctl meetings tags list [--prefix PREFIX] [--json]
jardctl meetings tags add ID TAG [--json]
jardctl meetings tags remove ID TAG [--json]
Use --tag TAG with meetings list or meetings search. ID can be a UUID, unique prefix or latest.";

const MEETING: &str = "coalesce(json_extract(s.options,'$.meeting'),json_extract(s.options,'$.sourceSpeakerTurns'),0)";

pub fn key(name: &str) -> Result<String, CliError> {
    if name.trim().is_empty()
        || name.trim().chars().count() > 80
        || name.chars().any(char::is_control)
    {
        return Err(CliError::value(
            "Use a single-line tag of 1 to 80 characters.",
        ));
    }
    Ok(casefold(name.trim()))
}

pub fn names(db: &Connection, id: &str) -> Result<Vec<String>, CliError> {
    let mut stmt =
        db.prepare("SELECT name FROM meeting_tags WHERE session_id=? ORDER BY tag_key")?;
    Ok(stmt
        .query_map([id], |r| r.get(0))?
        .collect::<Result<_, _>>()?)
}

fn list(store: &SessionStore, prefix: &str) -> Result<Value, CliError> {
    let mut tags = vec![];
    if store.has_db() {
        let conn = store.connect()?;
        if SessionStore::table_exists(&conn, "meeting_tags")? {
            let source = SessionStore::readable_source(&conn)?;
            let mut stmt = conn.prepare(&format!(
                "SELECT min(t.name), count(*) FROM meeting_tags t JOIN {source} s ON s.id=t.session_id
                 WHERE {MEETING} AND instr(t.tag_key, ?)=1 GROUP BY t.tag_key ORDER BY t.tag_key"
            ))?;
            for row in stmt.query_map([casefold(prefix.trim())], |row| {
                Ok(json!({"name":row.get::<_,String>(0)?, "meetings":row.get::<_,i64>(1)?}))
            })? {
                tags.push(row?);
            }
        }
    }
    Ok(json!({"version":1, "tags":tags}))
}

fn edit(store: &SessionStore, id: &str, name: &str, add: bool) -> Result<Value, CliError> {
    let tag = key(name)?;
    if !store.has_db() {
        return Err(CliError::missing(id));
    }
    let mut db = Connection::open_with_flags(
        &store.db_path,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NOFOLLOW,
    )?;
    db.busy_timeout(Duration::from_secs(5))?;
    db.execute_batch("PRAGMA foreign_keys=ON;")?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let source = SessionStore::readable_source(&tx)?;
    let latest = id == "latest";
    let prefix = id.to_ascii_lowercase();
    if !latest
        && (!(6..=36).contains(&id.len())
            || !id.bytes().all(|c| c.is_ascii_hexdigit() || c == b'-'))
    {
        return Err(CliError::missing(id));
    }
    // Resolve and validate under the same lock as the write. Expired or trashed
    // meetings must not be brought back by adding a tag.
    let matched = {
        let mut stmt = tx.prepare(&format!(
            "SELECT s.id, s.status FROM {source} s WHERE {MEETING} AND (?1 OR s.id GLOB ?2)
             ORDER BY coalesce(json_extract(s.options,'$.meetingStartedAt'),s.created) DESC,s.id DESC LIMIT 2"))?;
        stmt.query_map(params![latest, format!("{prefix}*")], |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
        })?
        .collect::<Result<Vec<_>, _>>()?
    };
    let Some((id, status)) = matched.first() else {
        return Err(CliError::missing(id));
    };
    if !latest && matched.len() != 1 {
        return Err(CliError::value("That meeting ID prefix is ambiguous."));
    }
    if !matches!(status.as_str(), "complete" | "failed" | "error") {
        return Err(CliError::value(
            "Wait for the meeting to finish before editing its tags.",
        ));
    }
    tx.execute_batch(
        "CREATE TABLE IF NOT EXISTS meeting_tags(
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        tag_key TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY(session_id, tag_key)
    ) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS meeting_tags_lookup ON meeting_tags(tag_key, session_id);",
    )?;
    if add {
        let spelling: Option<String> = tx.query_row(&format!(
            "SELECT t.name FROM meeting_tags t JOIN {source} s ON s.id=t.session_id WHERE t.tag_key=? LIMIT 1"
        ), [&tag],|row|row.get(0)).optional()?;
        tx.execute(
            "INSERT INTO meeting_tags VALUES(?,?,?) ON CONFLICT DO NOTHING",
            params![id, tag, spelling.as_deref().unwrap_or(name.trim())],
        )?;
    } else {
        tx.execute(
            "DELETE FROM meeting_tags WHERE session_id=? AND tag_key=?",
            params![id, tag],
        )?;
    }
    let tags = names(&tx, id)?;
    tx.commit()?;
    Ok(json!({"version":1,"id":id,"tags":tags}))
}

pub fn run(store: &SessionStore, args: &[String], json_out: bool) -> Result<(), CliError> {
    let args: Vec<&str> = args
        .iter()
        .map(String::as_str)
        .filter(|s| *s != "--json")
        .collect();
    let result = match args.as_slice() {
        ["list"] => list(store, "")?,
        ["list", "--prefix", p] => list(store, p)?,
        ["list", p] if p.starts_with("--prefix=") => list(store, &p[9..])?,
        [action @ ("add" | "remove"), id, name] => edit(store, id, name, *action == "add")?,
        _ => return Err(CliError::usage(HELP)),
    };
    if json_out {
        println!("{result}");
    } else if let Some(tags) = result["tags"].as_array() {
        for item in tags {
            if let Some(s) = item.as_str() {
                println!("{s}");
            } else {
                println!(
                    "{}\t{}",
                    item["name"].as_str().unwrap_or_default(),
                    item["meetings"]
                );
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn tags_are_idempotent_and_follow_library_visibility() {
        let store = SessionStore::new(
            std::env::temp_dir()
                .canonicalize()
                .unwrap()
                .join(uuid::Uuid::new_v4().to_string()),
        );
        std::fs::create_dir(&store.root).unwrap();
        let db = Connection::open(&store.db_path).unwrap();
        db.execute_batch(r#"PRAGMA foreign_keys=ON;
        CREATE TABLE sessions(id TEXT PRIMARY KEY,options TEXT,status TEXT,created TEXT);
        INSERT INTO sessions VALUES ('aaaaaa1','{"meeting":true}','complete','1'),('aaaaaa2','{"meeting":true}','failed','2'),
          ('bbbbbb','{}','complete','3'),('cccccc','{"meeting":true}','processing','4');
        CREATE VIEW readable_sessions AS SELECT * FROM sessions WHERE created!='hidden';"#).unwrap();
        assert!(edit(&store, "aaaaaa", "x", true).is_err());
        assert!(edit(&store, "bbbbbb", "x", true).is_err());
        assert!(edit(&store, "latest", "x", true).is_err());
        assert!(edit(&store, "aaaaaa1", "x\ny", true).is_err());
        assert_eq!(list(&store, "").unwrap()["tags"], json!([]));
        assert!(!SessionStore::table_exists(&db, "meeting_tags").unwrap());
        for id in ["aaaaaa1", "aaaaaa2"] {
            edit(&store, id, " Jaro ", true).unwrap();
            assert_eq!(
                edit(&store, id, "jaro", true).unwrap()["tags"],
                json!(["Jaro"])
            );
        }
        assert_eq!(
            list(&store, "JA").unwrap()["tags"],
            json!([{"name":"Jaro","meetings":2}])
        );
        db.execute(
            "UPDATE sessions SET created='hidden' WHERE id='aaaaaa2'",
            [],
        )
        .unwrap();
        assert!(edit(&store, "aaaaaa2", "other", true).is_err());
        assert_eq!(list(&store, "").unwrap()["tags"][0]["meetings"], 1);
        assert_eq!(
            edit(&store, "aaaaaa1", "JARO", false).unwrap()["tags"],
            json!([])
        );
        db.execute("DELETE FROM sessions", []).unwrap();
        assert!(names(&db, "aaaaaa2").unwrap().is_empty());
        drop(db);
        std::fs::remove_dir_all(store.root).unwrap();
    }
}
