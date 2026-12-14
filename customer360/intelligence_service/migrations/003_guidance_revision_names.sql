-- Keep draft names with their content. Publication controls runtime metadata.
ALTER TABLE runtime_asset_revisions ADD COLUMN display_name VARCHAR(255) NULL;
