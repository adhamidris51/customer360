"""Expose existing successful-publication transcript freshness, not task cursors."""
from datetime import datetime, timezone


def transcript_publication_scope(connection, source):
    """Latest transcript-changing publication at or before the pinned publication.

    Identical retransmissions keep freshness. Failed writes become published on
    the next success, so ingestion start time is not a safe lower boundary.
    Missing legacy markers are unknown, never permission to scan all history.
    """
    marker = (source.get('counters') or {}).get('data_changes', {}).get('call_transcripts')
    if not marker:
        return None
    def stamp(value):
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result
    upper = stamp(marker)
    selected = source
    rows = connection.execute(
        "SELECT ingestion_id,completed_at,source_kind,counters FROM ingestion_runs "
        "WHERE status='succeeded' AND source_kind IN "
        "('customer360_workspace','customer360_generated_workspace','customer360_calls_workspace') "
        "AND completed_at<=%s AND ingestion_id<>%s ORDER BY completed_at DESC",
        (source['completed_at'], source['ingestion_id']),
    ).fetchall()
    for previous in rows:
        prior = (previous.get('counters') or {}).get('data_changes', {}).get('call_transcripts')
        if not prior:
            return None
        lower = stamp(prior)
        if lower > upper:
            return None
        if lower == upper:
            selected = previous
            continue
        return {
            'source': selected,
            'publication_id': selected['ingestion_id'],
            'published_at': selected['completed_at'].isoformat(),
            'since_at': lower.isoformat(), 'through_at': upper.isoformat(),
            'query_field': 'transcript_updated_at',
            'bounds': 'exclusive_since_inclusive_through',
        }
    return None
