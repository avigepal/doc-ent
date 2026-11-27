"""Wording rules that decide whether a message asks for work (a file, a change) or is a question."""

import pytest

from app.agent.intent import is_question, is_work_request, mentions_files, output_format_named

WORK = [
    "make a excel from these files", "make a excel of John Smith", "make a excel from salary data",
    "make excel of all invoices", "can you make an excel of each NGO?", "please create an exel sheet of vendors",
    "i want a spreadsheet of all employees", "i need excell of John Smith details", "give me an excel of all files",
    "excel of John Smith", "excel for salary data", "csv of all invoices", "build a spread sheet from this pdf",
    "pull the tables from this pdf into excel", "extract tables to csv", "export this data as csv",
    "export it to excel", "convert this pdf to word", "convert to pdf", "make a word version of this",
    "give me a word file of this", "create pdf of john's details", "list all invoices in excel",
    "put these in a spreadsheet", "put john's data into xlsx", "summarize this as a pdf", "add the phone number",
    "add a column for city", "now as csv", "now in excel", "same but as pdf", "generate a xlsx with names and emails",
    "prepare a excel report of sales", "could you please build me a csv?", "make a list of people in xls",
    "i would like you to create a spreadsheet", "kindly make excel", "make a table of vendors", "collect all emails in excel",
    "find all invoices and put them in an excel", "look at these files and make an excel", "put these in an excel file",
    "is it possible to make an excel of vendors?", "list all invoices in an excel sheet", "send me an excel of sales",
    "what i need is an excel of vendors", "generate excel report", "create a new csv from sheet 2", "same thing in csv please",
    "fix the spelling in this file", "translate this document to Hindi", "compile all contacts into a spreadsheet",
    # no verb, but "details of ..." ending in a format asks for that file
    "details of x in xlsx", "all details about x in excel", "the details of John Smith in an excel file",
    "full details of all vendors as csv", "everything about Acme in a spreadsheet", "data of all employees in excel please",
    "info on x in pdf", "complete information about x in xlsx format",
]
NOT_WORK = [
    "what is the seller name?", "Seller name", "how do I make an excel file?", "how to convert pdf to word",
    "what is in the excel file?", "which invoices are in the csv", "find invoice 12 in the excel file",
    "summarize in one word", "who is John Smith", "hello", "thanks", "give me details of John",
    "I have attached an excel file, who has the highest salary?", "I uploaded a csv. What is the total of column B?",
    "whats the total in excel", "count the rows in excel sheet", "John's salary in excel file", "i need the total from an excel",
    "excel experience", "Excel", "seller name in pdf", "mentions of Acme in pdf", "Word count of the contract",
    "there is a pdf in the folder about leave policy, what does it say?", "give me word for word the termination clause",
    "Export duty rates", "Change order 12", "Make and model of the car", "update on the merger", "pdf", "csv",
    "how do I find invoices and make an excel", "who's the owner of the excel", "what excel files do i have?",
    "i want to know the total", "show me what the csv says", "give me the details from a pdf", "list all names from an excel",
    "show the rows of a csv",
    "does the spreadsheet mention Acme?", "where is Acme mentioned", "show me the revenue", "can you explain this?",
    # the file named is where the details are, not the result
    "details of x in the excel file", "details of x in excel files", "details of x from the xlsx", "details of the excel",
    "data in excel", "details of x in excel are wrong", "what are the details of x in excel",
]


@pytest.mark.parametrize("message", WORK)
def test_a_request_to_make_or_change_something_is_work(message):
    assert is_work_request(message)


@pytest.mark.parametrize("message", NOT_WORK)
def test_a_question_or_small_talk_is_not_work(message):
    assert not is_work_request(message)


@pytest.mark.parametrize(
    "message,fmt",
    [
        ("make a exel of x", "xlsx"),
        ("extract tables to csv", "csv"),
        ("now as pdf", "pdf"),
        ("make a word version of this", "docx"),
        ("convert this pdf to word", "docx"),  # the pdf is the source
        ("build a spread sheet from this pdf", "xlsx"),
        ("find invoice 12 in the excel file", None),
        ("summarize in one word", None),
        ("what do the excel files say", None),
        ("in other words, what happened", None),
        ("put these in an excel file", "xlsx"),
        ("find all invoices and put them in an excel", "xlsx"),
        ("I have attached an excel file, who has the highest salary?", None),
        ("give me word for word the termination clause", None),
        ("is it possible to make an excel of vendors?", "xlsx"),
    ],
)
def test_the_format_named_is_the_target_not_the_source(message, fmt):
    assert output_format_named(message) == fmt


def test_a_polite_request_is_not_a_question():
    assert is_question("how do I make an excel file?")
    assert not is_question("can you make an excel?")
    assert not is_question("Seller name")
    assert is_question("who is John Smith")


def test_files_are_mentioned():
    assert mentions_files("summarise these files")
    assert mentions_files("translate this document to Hindi")
    assert not mentions_files("write me a poem")


def test_a_message_that_brings_its_own_text():
    from app.agent.intent import carries_text

    assert carries_text("rewrite this text in a formal tone: hi bob, the thing is late and we are sorry about it")
    assert carries_text("fix this letter:\nDear Sir")
    assert carries_text("translate this article " + "word " * 100)
    assert not carries_text("rewrite this file in French")
    assert not carries_text("make a excel with columns: name, date")
