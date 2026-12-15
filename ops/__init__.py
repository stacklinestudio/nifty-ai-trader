"""Phase 2 Piece 21: operator commands (backup, restore-check, daily-reconcile).

Every function here only READS the live database (sqlite `mode=ro`). Backups
are written to NEW files outside the repository; nothing is ever restored
over production data.
"""
