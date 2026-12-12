import unittest
from unittest.mock import patch

from review_frontend import BrowserReview


class TicketListItems(unittest.TestCase):
    def test_select_clickable_listitem_with_nested_matching_title(self):
        panel = '''
- list "Заявки" [ref=f6e25]:
  - listitem [ref=f6e26] [cursor=pointer]:
    - generic [ref=f6e27]: Другая заявка
  - listitem [ref=f6e32] [cursor=pointer]:
    - generic [ref=f6e33]: Не загружается месячный отчёт
  - listitem [ref=f6e38]:
    - generic [ref=f6e39]: Без действия
- generic: Название вне списка
'''
        self.assertEqual(BrowserReview.listitem_ref(panel, "Не загружается месячный отчёт"), "f6e32")
        self.assertIsNone(BrowserReview.listitem_ref(panel, "Название вне списка"))
        self.assertIsNone(BrowserReview.listitem_ref(panel, "Без действия"))
        quoted = "    - 'listitem \"Заявка 1: Не загружается месячный отчёт. Статус: Новая\" [ref=f6e148] [cursor=pointer]':\n" \
                 "      - paragraph [ref=f6e149]: Не загружается месячный отчёт\n"
        self.assertEqual(BrowserReview.listitem_ref(quoted, "Не загружается месячный отчёт"), "f6e148")
        cards = '- listitem [ref=e26]:\n  - heading "Other" [level=3] [ref=e27]\n  - button "Открыть заявку" [ref=e28]\n' \
                '- listitem [ref=e30]:\n  - heading "Ticket title" [level=3] [ref=e31]\n  - button "Открыть заявку" [ref=e32]'
        self.assertEqual(BrowserReview.listitem_ref(cards, "Ticket title"), "e32")
        unnamed_button = '- button [ref=e50] [cursor=pointer]:\n  - article:\n    - heading "Ticket title" [level=2] [ref=e51]'
        self.assertEqual(BrowserReview.listitem_ref(unnamed_button, "Ticket title"), "e50")

    def test_description_already_visible_in_summary_needs_detail_specific_evidence(self):
        browser = object.__new__(BrowserReview)
        browser.first = {"title": "Ticket title", "description": "Full description"}
        before = '- paragraph: Full description'
        self.assertFalse(browser.detail_opened(before, before))
        after = before + '\n- dialog "Карточка заявки":\n  - button "Закрыть" [ref=e5]'
        self.assertTrue(browser.detail_opened(after, before))
        self.assertTrue(browser.detail_opened(before + '\n- group "Изменить статус" [ref=e12]:', before))

    def test_open_detail_clicks_real_listitem_using_the_existing_verification(self):
        browser = object.__new__(BrowserReview)
        browser.first = {"title": "Ticket title", "description": "The complete ticket description"}
        panel = '- listitem [ref=e12] [cursor=pointer]:\n  - generic [ref=e13]: Ticket title'
        detail = '- paragraph: The complete ticket description'
        with patch.object(browser, "home", return_value=panel), patch.object(browser, "snapshot", return_value=detail), \
                patch.object(browser, "pw") as actions, patch("review_frontend.time.sleep"):
            self.assertEqual(browser.open_detail(), detail)
        actions.assert_called_once_with("click", "e12")

    def test_status_apply_button_is_clicked(self):
        browser = object.__new__(BrowserReview)
        browser.first = {"description": "Full description"}
        state = '- combobox "Новый статус" [ref=e12]\n- button "Применить статус" [ref=e13] [cursor=pointer]'
        with patch.object(browser, "snapshot", return_value=state), patch.object(browser, "pw") as actions, patch("review_frontend.time.sleep"):
            browser.save_if_present("status")
        actions.assert_called_once_with("click", "e13")

    def test_mobile_status_group_with_enabled_radio_controls(self):
        panel = '- group "Статус заявки" [ref=e1]:\n  - generic [ref=e2]:\n    - radio "В работе" [ref=e3]'
        self.assertTrue(BrowserReview.status_edit_available(panel))
        self.assertFalse(BrowserReview.status_edit_available(panel + ' [disabled]'))

    def test_api_error_alert_contains_a_load_list_retry(self):
        snapshot = '- button "Загрузить список" [ref=e5]\n- alert [ref=e6]:\n  - generic: Ошибка API\n  - button "Загрузить список" [ref=e7]'
        self.assertEqual(BrowserReview.retry_ref(snapshot), "e7")
        self.assertIsNone(BrowserReview.retry_ref(snapshot.splitlines()[0]))

    def test_native_filter_option_with_count_badge(self):
        browser = object.__new__(BrowserReview)
        panel = '- combobox "Статус" [ref=e12]\n  - option "В работе (6)"'
        dynamic = '### Result\n[{"label":"В работе (6)","value":"in_progress"}]\n### Ran Playwright code'
        with patch.object(browser, "snapshot", return_value=panel), patch.object(browser, "pw", side_effect=[dynamic, ""]) as actions, \
                patch("review_frontend.time.sleep"):
            browser.choose("статус", "В работе")
        self.assertEqual(actions.call_args_list[-1].args, ("select", "e12", "in_progress"))

    def test_direct_detail_action_is_used_instead_of_list_filter(self):
        browser = object.__new__(BrowserReview)
        panel = '- combobox "Статус" [ref=e10]\n- group "Изменение статуса заявки" [ref=e20]:\n' \
                '  - button "Новая" [ref=e21] [disabled]\n  - button "В работе" [ref=e22]\n' \
                '- group "Назначение исполнителя заявки" [ref=e30]:\n  - button "Борис Соколов" [ref=e31]'
        with patch.object(browser, "snapshot", return_value=panel), patch.object(browser, "pw") as actions, \
                patch("review_frontend.time.sleep"):
            browser.choose("статус", "В работе", last=True)
            browser.choose("исполнител", "Борис Соколов", last=True)
        self.assertEqual([call.args for call in actions.call_args_list], [("click", "e22"), ("click", "e31")])


if __name__ == "__main__":
    unittest.main()
