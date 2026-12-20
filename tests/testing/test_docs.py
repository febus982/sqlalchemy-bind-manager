#  Copyright (c) 2024 Federico Busetti <729029+febus982@users.noreply.github.com>
#
#  Permission is hereby granted, free of charge, to any person obtaining a
#  copy of this software and associated documentation files (the "Software"),
#  to deal in the Software without restriction, including without limitation
#  the rights to use, copy, modify, merge, publish, distribute, sublicense,
#  and/or sell copies of the Software, and to permit persons to whom the
#  Software is furnished to do so, subject to the following conditions:
#
#  The above copyright notice and this permission notice shall be included in
#  all copies or substantial portions of the Software.
#
#  THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
#  IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
#  FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL
#  THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
#  LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
#  FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
#  DEALINGS IN THE SOFTWARE.

"""Runs the examples of the documentation, which mypy checks in tests/type_checks."""

# Modules, not their tests: pytest would collect imported test functions here
from tests.type_checks import dependency_injection, testing_docs
from tests.type_checks.testing_docs import books_uow  # noqa: F401 (a fixture)


async def test_dependency_injection_examples():
    await dependency_injection.test_unavailable_book_is_refused()


async def test_testing_page_examples(books_uow):  # noqa: F811
    await testing_docs.test_checkout_commits_and_confirms()
    await testing_docs.test_available_count_reads_only()
    await testing_docs.test_available_count()
    await testing_docs.test_find_available(books_uow)
