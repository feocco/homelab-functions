# Throwaway: Verify ruleset test, never merge.
def _never_called(conn):
    conn.execute("DROP TABLE notifications")
