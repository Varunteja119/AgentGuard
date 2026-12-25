from contextlib import closing
from agentguard import connect, submit


def refund(amount, order="A"):
    return dict(tool="refund", amount=amount, order=order)


def run(db, request, call, role="support"):
    return submit(db, tenant="shop", actor="sam", role=role, request=request, call=call)


if __name__ == "__main__":
    with closing(connect()) as db:
        for key, action in [
            ("1", refund(7500)), ("1", refund(7500)), ("1", refund(1)),
            ("2", refund(3000)), ("3", refund(100, "B")),
            ("4", refund(2500)),
        ]:
            print(key, action, "=>", *run(db, key, action))
        print("Total simulated refunds in fils:", db.execute("SELECT SUM(amount) FROM refunds").fetchone()[0])
