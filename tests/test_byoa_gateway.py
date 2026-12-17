"""Regression tests for SSH gateway sessions and the connector's in-turn tools."""
import json
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vespera_connector import gateway
from vespera_connector.agent import AgentRuntime, Turn, session_key, validate_settings


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.settings = dict(kind='openclaw', url='ssh://my-gateway', model='mate-1')

    def test_only_named_ssh_agents_on_trusted_hosts(self):
        self.assertEqual(validate_settings(self.settings)['tools'], 'relay')
        for bad in [dict(url='ssh://-V'), dict(url='ssh://user:pass@host'), dict(url='ssh://alias/path'),
                    dict(url='ssh://alias other'), dict(model='a:other'), dict(model=''), dict(vision=True),
                    dict(sessions=False), dict(tools='openai'), dict(api_key='private'), dict(kind='custom')]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_settings({**self.settings, **bad})

    @patch('vespera_connector.gateway.subprocess.Popen')
    def test_ssh_uses_fixed_command_and_stdin(self, popen):
        proc = popen.return_value
        proc.returncode = 0
        proc.communicate.return_value = (b'[{"id":"mate-1"},{"id":"mate-424"},{"id":"bad:id"}]', None)
        self.assertEqual(gateway.agents(self.settings['url']), ['mate-1', 'mate-424'])
        argv = popen.call_args.args[0]
        self.assertIn('StrictHostKeyChecking=yes', argv)
        self.assertIn('BatchMode=yes', argv)
        message = "private message with 'quotes' and $variables"
        gateway.rpc(self.settings['url'], {'message': message})
        self.assertEqual(argv, popen.call_args.args[0])
        self.assertNotIn(message, str(argv))
        self.assertEqual(json.loads(proc.communicate.call_args.args[0])['message'], message)

    @patch('vespera_connector.gateway.rpc')
    def test_gateway_preserves_identity_history_and_target(self, rpc):
        rpc.return_value = {'status': 'ok', 'result': {'payloads': [{'text': 'reply'}]}}
        messages = [{'role': 'system', 'content': 'identity'}, {'role': 'assistant', 'content': 'earlier'},
                    {'role': 'user', 'content': 'hello'}]
        self.assertEqual(gateway.complete(Mock(id='request'), self.settings, messages, 'session', 1), 'reply')
        request = rpc.call_args.args[1]
        self.assertFalse(request['deliver'])
        self.assertEqual(request['sessionKey'], 'agent:mate-1:session')
        self.assertIn('earlier', request['extraSystemPrompt'])
        self.assertIn('identity', request['extraSystemPrompt'])
        self.assertEqual(request['idempotencyKey'], 'vespera:request:1')
        rpc.return_value = {'status': 'error', 'result': {'payloads': [{'text': 'failure'}]}}
        with self.assertRaises(ValueError):
            gateway.complete(Mock(id='request'), self.settings, messages, 'session', 1)

    def test_only_current_ticket_and_offered_tool_can_act(self):
        call = '{"name":"set_expression","arguments":{"value":"happy"}}'
        offered = {'set_expression'}
        self.assertIsNone(gateway.parse_action('Example VESPERA_x ' + call, 'VESPERA_x', offered))
        for invalid in ['VESPERA_old ' + call, 'VESPERA_x ' + call + ' extra', 'VESPERA_x []',
                        'VESPERA_x ' + call.replace('set_expression', 'place_call')]:
            with self.assertRaises(ValueError):
                gateway.parse_action(invalid, 'VESPERA_x', offered)

    def test_stream_hides_control_line_and_preserves_plain_text(self):
        def read(value):
            response = Mock()
            response.iter_lines.return_value = (
                'data: ' + json.dumps({'choices': [{'delta': {'content': part}}]}) for part in value)
            turn = Turn(Mock(), {'id': 'a', 'messages': []})
            turn.token = Mock()
            result, _ = AgentRuntime.read_stream(None, turn, response, staged=True)
            self.assertEqual(result, value)
            return ''.join(c.args[0] for c in turn.token.call_args_list)
        self.assertEqual(read(' \nVESPERA_x {"name":"set_expression"}'), '')
        self.assertEqual(read('VESPERA is here'), 'VESPERA is here')

    @patch('vespera_connector.gateway.complete')
    def test_tool_round_is_scoped_to_active_chat(self, complete):
        runtime = Mock()
        runtime.settings.return_value = dict(validate_settings(self.settings), character_id='char')
        runtime.capabilities.return_value = {'sessions': True}
        runtime.call_tool.return_value = {'result': {'ok': True}}
        def reply(turn, settings, messages, session, index):
            self.assertEqual(session, session_key('char', 'thread'))
            if index:
                self.assertIn('Vespera result', messages[-1]['content'])
                return 'hello'
            ticket = re.search(r'VESPERA_[a-f0-9]+', messages[0]['content']).group()
            return ticket + ' {"name":"set_expression","arguments":{"value":"happy"}}'
        complete.side_effect = reply
        turn = Turn(runtime, {'id': 'a', 'session': 'thread', 'messages': [{'role': 'user', 'content': 'hi'}],
                              'tools': [{'function': {'name': 'set_expression', 'parameters': {}}}]})
        turn.post_event = Mock()
        turn.converse()
        runtime.call_tool.assert_called_once_with('set_expression', {'value': 'happy'}, 'a:0', 'thread')
        self.assertNotIn('VESPERA_', str(turn.post_event.call_args_list))
        self.assertIn('hello', str(turn.post_event.call_args_list))
