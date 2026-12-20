import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock
import delivery as d
import takeover


class DeliveryAndNetwork(unittest.TestCase):
    def test_primary_network(self):
        engine = Mock()
        engine.networks.get.side_effect = lambda name: SimpleNamespace(id='id-'+name)
        cfg = {'HostConfig': {'NetworkMode':'primary'}, 'NetworkingConfig':
               {'EndpointsConfig': {'other':{}, 'primary':{'Aliases':['myapp']}}}}
        self.assertEqual(takeover.prepare_networks(cfg,engine), {'other':{}})
        self.assertEqual(list(cfg['NetworkingConfig']['EndpointsConfig']), ['primary'])
        cfg['HostConfig']['NetworkMode']='missing'
        with self.assertRaises(RuntimeError):
            takeover.prepare_networks(cfg,engine)

    def test_ntfy(self):
        with TemporaryDirectory() as data, patch('delivery.requests.post') as post, patch.dict('os.environ', {'UPDATE_WEBHOOK':''}):
            m=SimpleNamespace(data=Path(data),telegram_config=lambda:None)
            path=m.data/'push-ntfy.json'
            cfg={'topic':'demo','server':'https://ntfy.example/demo','events':['failure'],'enabled':False}
            path.write_text(json.dumps(cfg))
            self.assertFalse(d.send(m,'failure','demo'))
            post.assert_not_called()
            cfg['enabled']=True
            path.write_text(json.dumps(cfg))
            self.assertFalse(d.send(m,'available','demo'))
            post.assert_not_called()
            post.return_value.status_code=200
            post.return_value.json.return_value={'id':'1','topic':'other','event':'message'}
            with patch.object(d,'load_policy',return_value={'merge_window_seconds':60}), patch.dict(d._merge_cache,{},clear=True):
                self.assertFalse(d.send(m,'failure','demo')['ntfy'])
                self.assertEqual(post.call_args.args[0],'https://ntfy.example/')
                post.return_value.json.return_value['topic']='demo'
                self.assertTrue(d.send(m,'failure','demo')['ntfy'])
                self.assertFalse(d.send(m,'failure','demo'))
                self.assertEqual(post.call_count,2)
                self.assertTrue(d.recent(m)[0]['skipped'])


if __name__ == '__main__':
    unittest.main()
