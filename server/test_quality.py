#!/usr/bin/env python3
"""Check quality rejection and server-side repair without network calls."""
import importlib.util
import os
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gen = load("gen", "build_aic.py")

# Latin that a real text needs is tolerated: numerals, URLs, foreign phrases,
# brand names, edition notes.
assert gen.quality_issues("CHAPTER XII.", "ГЛАВА XII.") == []
assert gen.quality_issues("In 1250 A.D. the town burned", "В 1250 году Н.Э. город сгорел") == []
assert gen.quality_issues("So she began again: “Où est ma chatte?”", "И она снова начала: «Où est ma chatte?»") == []
assert gen.quality_issues("Publishers' information and formats: www.gutenberg.org/ebooks/11",
                          "Информация и форматы: www.gutenberg.org/ebooks/11") == []
assert gen.quality_issues("THE MILLENNIUM FULCRUM EDITION 3.0", "ИЗДАНИЕ MILLENNIUM FULCRUM 3.0") == []
assert gen.quality_issues("The cop watched", "Коп наблюдал") == []
assert gen.quality_issues("Oh dear!", "О боже, well") == []
# Ornamental separators carry no words and come back verbatim.
assert gen.quality_issues("* * * * * * * * * * * *", "* * * * * * * * * * * *") == []

# Chapter numerals and ornaments are kept verbatim by any correct translation.
assert gen.quality_issues("II.", "II.") == []
assert gen.quality_issues("THE RED-HEADED LEAGUE", "THE RED-HEADED LEAGUE") == []
# A foreign quotation kept in its own language is correct, not untranslated.
assert gen.quality_issues("“L’homme c’est rien—l’œuvre c’est tout,” as Gustave Flaubert wrote",
                          "«L’homme c’est rien — l’œuvre c’est tout», — как писал Гюстав Флобер") == []

# Untranslated or barely translated output is still rejected.
assert gen.quality_issues("Hello there", "") == ["empty"]
assert "untranslated_copy" in gen.quality_issues("Hello there friend", "Hello there friend")
assert "not_translated" in gen.quality_issues("She walked down the long road to town",
                                              "She walked down the long road to town, well")
# One Latin word inside a properly translated sentence is tolerated: "copa" is
# a single leftover, not an untranslated sentence.
assert gen.quality_issues("he saw a conscientious human policeman",
                          "он увидел добросовестного copa") == []
assert "not_translated" in gen.quality_issues("he saw a conscientious human policeman",
                                              "он saw a conscientious human policeman")
assert gen.quality_issues("She walked down the road to town", "Она шла по длинной дороге в город") == []

server = load("server", "cache_server.py")
source = "The cop watched the street"
key = str(gen.fnv1a(source))
results = {key: {"id": 0, "key": "00-0000", "translation": "The cop watched the street"}}
response = {0: {"id": 0, "key": f"00-{gen.fnv1a(source) & 0xffff:04x}", "translation": "Коп наблюдал"}}
with patch.object(server.gen, "translate_batch", return_value=response) as translate:
    bad, fixed = server.quality_repair("test", [{"sentence": source}], results, {})
    assert translate.call_args.args[0] == [(0, {"sentence": source})]
assert (bad, fixed) == (1, 1)
assert results[key]["translation"] == "Коп наблюдал"
assert results[key]["key"] == f"00-{gen.fnv1a(source) & 0xffff:04x}"
print("quality repair self-check OK")
