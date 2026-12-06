"""Scanner page: emergency contact verify sheet and call panel markup."""

from html.parser import HTMLParser

from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, override_settings

from admin_app.owner_live_status import live_status_json_payload, parse_owner_live_status
from admin_app.views import _notify_vehicle_context

VOID_TAGS = {
    'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input',
    'link', 'meta', 'source', 'track', 'wbr',
}


class _Node:
    def __init__(self, tag, attrs, parent):
        self.tag = tag
        self.attrs = dict(attrs)
        self.parent = parent
        self.children = []
        self.text = []

    @property
    def classes(self):
        return (self.attrs.get('class') or '').split()

    def iter(self):
        yield self
        for child in self.children:
            yield from child.iter()

    def all_text(self):
        return ' '.join(' '.join(n.text) for n in self.iter()).split()


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node('#root', [], None)
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs, self.cur)
        self.cur.children.append(node)
        if tag not in VOID_TAGS:
            self.cur = node

    def handle_endtag(self, tag):
        node = self.cur
        while node is not self.root and node.tag != tag:
            node = node.parent
        if node is not self.root:
            self.cur = node.parent

    def handle_data(self, data):
        self.cur.text.append(data)


def _parse(html):
    builder = _TreeBuilder()
    builder.feed(html)
    return builder.root


def _by_id(root, element_id):
    for node in root.iter():
        if node.attrs.get('id') == element_id:
            return node
    return None


def _context(**overrides):
    live = parse_owner_live_status({})
    ctx = {
        'vehicle_data': _notify_vehicle_context({
            'registrationNumber': 'KL07CD6001',
            'vehicleType': 'Car',
            'brand': 'Hyundai',
            'model': 'Creta',
        }),
        'owner_phone': '9999999999',
        'has_fcm_token': True,
        'push_ready': True,
        'call_route_did': '8000000000',
        'owner_phone_digits': '9999999999',
        'call_register_ready': True,
        'has_emergency_contact': True,
        'emergency_phone_digits': '9888888888',
        'vehicle_registration_last4': '6001',
        'owner_sms_ready': True,
        'emergency_sms_ready': False,
        'emergency_call_ready': True,
        'owner_sms_capable': True,
        'push_capable': True,
        'call_register_capable': True,
        'emergency_call_capable': True,
        'qr_id': 'TESTQR',
        'scanner_has_any_channel': True,
        'service_status_lines': [],
        'scanner_notify_show_terminal_sheet': False,
        'notify_session_expires_at': 9999999999,
        'notify_session_ttl_sec': 900,
        'notify_idle_timeout_sec': 300,
        'has_active_family_assignment': False,
        'owner_contact_display_name': '',
        'owner_live_status': live,
        'owner_live_status_json': live_status_json_payload(live),
        'vehicle_lost_mode': {'is_lost_mode': False},
        'lost_mode_auto_push': {},
    }
    ctx.update(overrides)
    return ctx


@override_settings(ALLOWED_HOSTS=['testserver'])
class EmergencyContactUiTests(SimpleTestCase):
    def render(self, **overrides):
        request = RequestFactory().get('/send-notification-final/TESTQR/')
        request.session = {}
        return render_to_string('send_notification.html', _context(**overrides), request=request)

    def setUp(self):
        self.html = self.render()
        self.tree = _parse(self.html)

    # --- Verify sheet -------------------------------------------------------

    def test_gate_keeps_ids_the_script_uses(self):
        for element_id in (
            'emergencyGateModal',
            'emergencyGateTitle',
            'vehiclePlateLast4Input',
            'vehiclePlateLast4Error',
            'emergencyGateConfirmBtn',
            'emergencyGateCancelBtn',
            'chooseEmergencyContactBtn',
        ):
            with self.subTest(element_id=element_id):
                self.assertIsNotNone(_by_id(self.tree, element_id))

    def test_gate_asks_if_emergency_and_lists_valid_uses(self):
        gate = _by_id(self.tree, 'emergencyGateModal')
        text = ' '.join(gate.all_text())
        self.assertIn('Is this an emergency?', text)
        for use in ('Medical emergency', 'Serious accident', 'Immediate danger'):
            self.assertIn(use, text)
        self.assertIn('Not for parking, sales or pranks.', text)

    def test_gate_drops_old_banner_and_legal_wall(self):
        self.assertNotIn('emergency-gate-illustration', self.html)
        self.assertNotIn('EMERGENCY USE', self.html)
        self.assertNotIn('class="emergency-gate-legal"', self.html)

    def test_plate_input_is_four_digit_numeric_inside_plate(self):
        inp = _by_id(self.tree, 'vehiclePlateLast4Input')
        self.assertEqual(inp.attrs.get('maxlength'), '4')
        self.assertEqual(inp.attrs.get('inputmode'), 'numeric')
        self.assertEqual(inp.attrs.get('pattern'), '[0-9]*')
        self.assertIn('eg-plate', inp.parent.classes)
        described = inp.attrs.get('aria-describedby', '').split()
        self.assertIn('vehiclePlateLast4Error', described)
        self.assertIsNotNone(_by_id(self.tree, 'vehiclePlateLast4Hint'))

    def test_gate_buttons_have_clear_labels(self):
        confirm = _by_id(self.tree, 'emergencyGateConfirmBtn')
        cancel = _by_id(self.tree, 'emergencyGateCancelBtn')
        self.assertEqual(' '.join(confirm.all_text()), 'Verify and continue')
        self.assertEqual(' '.join(cancel.all_text()), 'Go back')

    def test_gate_offers_112(self):
        gate = _by_id(self.tree, 'emergencyGateModal')
        links = [n for n in gate.iter() if n.tag == 'a' and n.attrs.get('href') == 'tel:112']
        self.assertEqual(len(links), 1)

    # --- Call panel ---------------------------------------------------------

    def test_call_panel_has_heading_steps_and_privacy_line(self):
        panel = _by_id(self.tree, 'notifyEmergencyCallPanel')
        self.assertIn('hidden', panel.attrs)
        text = ' '.join(panel.all_text())
        self.assertIn('Vehicle verified', text)
        self.assertIn('Call emergency contact', text)
        steps = [n for n in panel.iter() if n.tag == 'li']
        self.assertEqual(len(steps), 3)
        self.assertIn('owner’s numbers stay private', text)

    def test_swipe_slot_is_direct_child_of_panel(self):
        # syncEmergencyCallLayout() does panel.insertBefore(phoneBlock, slot),
        # which throws unless the slot is a direct child of the panel.
        panel = _by_id(self.tree, 'notifyEmergencyCallPanel')
        direct = [c for c in panel.children if 'notify-emergency-swipe-slot' in c.classes]
        self.assertEqual(len(direct), 1)

    def test_swipe_track_dials_call_route(self):
        track = _by_id(self.tree, 'notifyEmergencySwipeCallTrack')
        self.assertEqual(track.tag, 'a')
        self.assertEqual(track.attrs.get('href'), 'tel:+918000000000')
        self.assertIsNotNone(_by_id(self.tree, 'notifyEmergencySwipeCallThumb'))
        self.assertIsNotNone(_by_id(self.tree, 'notifyEmergencySwipeCallLabel'))

    def test_swipe_track_css_is_block_so_it_has_size(self):
        # The track is an <a>; without display:block it collapses to 0x0.
        rule_start = self.html.index('body.notify-app .notify-swipe-call-track {')
        rule = self.html[rule_start:self.html.index('}', rule_start)]
        self.assertIn('display: block;', rule)
        self.assertIn('height: 56px;', rule)

    def test_call_panel_lead_is_empty_until_cooldown(self):
        lead = _by_id(self.tree, 'notifyEmergencyCallPanelLead')
        self.assertEqual(lead.all_text(), [])
        self.assertIn("var NOTIFY_EMERGENCY_PANEL_LEAD_DEFAULT = '';", self.html)
        self.assertIn('.notify-emergency-call-lead:empty', self.html)

    # --- Without an emergency contact -----------------------------------------

    def test_no_emergency_contact_means_no_gate(self):
        html = self.render(
            has_emergency_contact=False,
            emergency_phone_digits='',
            emergency_call_ready=False,
            emergency_call_capable=False,
        )
        tree = _parse(html)
        self.assertIsNone(_by_id(tree, 'emergencyGateModal'))
        self.assertIsNone(_by_id(tree, 'chooseEmergencyContactBtn'))
