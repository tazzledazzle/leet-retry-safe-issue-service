ALTER TABLE issues ADD COLUMN regression_of uuid REFERENCES issues(id);
CREATE INDEX issues_regressions ON issues (regression_of, seq) WHERE regression_of IS NOT NULL;

ALTER TABLE issue_views ADD COLUMN regression_of uuid REFERENCES issue_views(id);
CREATE INDEX issue_views_regressions ON issue_views (regression_of, seq) WHERE regression_of IS NOT NULL;
