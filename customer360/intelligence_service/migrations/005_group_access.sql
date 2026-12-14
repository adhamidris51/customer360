CREATE TABLE IF NOT EXISTS approved_groups (
    corp_id VARCHAR(255) NOT NULL,
    conversation_id VARCHAR(255) NOT NULL,
    display_name VARCHAR(255) NOT NULL,
    principal_id VARCHAR(255) NOT NULL,
    revision INT NOT NULL DEFAULT 1,
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (corp_id, conversation_id),
    UNIQUE KEY uq_group_principal (principal_id),
    FOREIGN KEY (principal_id) REFERENCES principals(principal_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
