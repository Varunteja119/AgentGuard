"""Local gateway for simulated AED refunds. All monetary values are fils."""
import json
import sqlite3

AUTO_LIMIT = 10_000


def policy(role, tenant, call, order, refunded):
    if role != "support":
        return "deny", "role"
    if call.get("tool") != "refund":
        return "deny", "tool"
    if set(call) != {"tool", "order", "amount"}:
        return "deny", "fields"
    amount = call["amount"]
    if type(amount) is not int or amount <= 0:
        return "deny", "amount"
    if not order or order[0] != tenant:
        return "deny", "order unavailable"
    if refunded + amount > order[1]:
        return "deny", "exceeds payment"
    if refunded + amount > AUTO_LIMIT:
        return "review", "cumulative limit"
    return "allow", "within limit"


def connect(path=":memory:"):
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, tenant TEXT, paid INTEGER);
        INSERT OR IGNORE INTO orders VALUES ('A','shop',30000), ('B','other',20000);
        CREATE TABLE IF NOT EXISTS ledger(
            tenant TEXT, actor TEXT, request TEXT, payload TEXT, result TEXT,
            PRIMARY KEY(tenant, actor, request));
        CREATE TABLE IF NOT EXISTS refunds(order_id TEXT, amount INTEGER);
        CREATE TABLE IF NOT EXISTS audit(
            id INTEGER PRIMARY KEY, created TEXT DEFAULT CURRENT_TIMESTAMP,
            tenant TEXT, actor TEXT, request TEXT, result TEXT);
    """)
    return db


def submit(db, *, tenant, actor, role, request, call):
    """Trusted host supplies identity and request ID. Only call comes from the agent."""
    if not isinstance(call, dict) or not all(
        isinstance(x, str) and x.strip() for x in (tenant, actor, role, request)
    ):
        raise ValueError("Invalid envelope")
    payload = json.dumps([role, call], sort_keys=True, allow_nan=False)
    _, call = json.loads(payload)
    key = tenant, actor, request
    with db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute(
            "SELECT payload, result FROM ledger WHERE tenant=? AND actor=? AND request=?",
            key,
        ).fetchone()
        if previous:
            if previous[0] == payload:
                result = "replay", previous[1]
            else:
                result = "deny", "request ID conflict"
        else:
            oid = call.get("order")
            if not isinstance(oid, str):
                oid = None
            order = db.execute("SELECT tenant, paid FROM orders WHERE id=?", (oid,)).fetchone()
            total = db.execute(
                "SELECT COALESCE(SUM(amount),0) FROM refunds WHERE order_id=?", (oid,)
            ).fetchone()[0]
            result = policy(role, tenant, call, order, total)
            if result[0] == "allow":
                db.execute("INSERT INTO refunds VALUES (?,?)", (oid, call["amount"]))
            db.execute("INSERT INTO ledger VALUES (?,?,?,?,?)", (*key, payload, " ".join(result)))
        db.execute(
            "INSERT INTO audit(tenant,actor,request,result) VALUES (?,?,?,?)",
            (*key, " ".join(result)),
        )
    return result
