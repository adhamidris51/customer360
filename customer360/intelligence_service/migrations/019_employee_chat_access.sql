-- Interactive chat is independent of customer scope and proactive report delivery.
-- Existing accounts retain their current chat access.
ALTER TABLE principals ADD COLUMN chat_enabled BOOLEAN NOT NULL DEFAULT TRUE;
