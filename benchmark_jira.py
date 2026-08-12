import time
from datetime import datetime
from unittest.mock import Mock, MagicMock
from decimal import Decimal

# Mock objects required
class MockAuthor:
    def __init__(self):
        self.name = "testuser"
        self.emailAddress = "testuser@example.com"

class MockWorklog:
    def __init__(self, started):
        self.started = started
        self.author = MockAuthor()
        self.timeSpentSeconds = 3600
        self.comment = "Test worklog"

class MockIssue:
    def __init__(self, key):
        self.key = key
        self.fields = Mock()
        self.fields.summary = "Test issue summary"
        self.fields.project = Mock()
        self.fields.project.name = "Test Project"

class MockJira:
    def __init__(self):
        pass

    def search_issues(self, jql, expand, maxResults):
        issues = []
        for i in range(50):  # 50 issues
            issues.append(MockIssue(f"TEST-{i}"))
        return issues

    def worklogs(self, issue_key):
        worklogs = []
        for i in range(20):  # 20 worklogs per issue = 1000 total
            # alternate dates within and outside range
            if i % 2 == 0:
                worklogs.append(MockWorklog("2023-01-15T12:00:00.000+0000"))
            else:
                worklogs.append(MockWorklog("2023-02-15T12:00:00.000+0000"))
        return worklogs

from jira_client import JiraClient
import logging
logging.basicConfig(level=logging.ERROR)

def run_benchmark():
    client = JiraClient()
    client.jira = MockJira()

    start_time = time.perf_counter()

    # Run 10 iterations to get a good measurement
    for _ in range(10):
        client.get_worklogs_for_project("TEST", "2023-01-01", "2023-01-31")

    end_time = time.perf_counter()

    duration = end_time - start_time
    print(f"Benchmark duration for 10 iterations: {duration:.4f} seconds")
    return duration

if __name__ == "__main__":
    run_benchmark()
