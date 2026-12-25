# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""Two hosts make the docker network of one Neutron subnet at once.

Each looks for the subnetpool of the subnet, finds none and creates one:
Neutron does not refuse a second pool of the same name.
"""

from unittest import mock

from oslo_serialization import jsonutils
from oslo_utils import uuidutils

from kuryr.lib import utils as lib_utils
from kuryr_libnetwork import controllers
from kuryr_libnetwork.tests.unit import base

CIDR = '192.168.240.0/24'
GATEWAY = '192.168.240.1'


class FakeNeutron(object):
    """The calls kuryr makes for an existing network and subnet."""

    def __init__(self):
        self.subnetpools = []
        self.networks = [{'id': 'net-1', 'shared': False, 'tags': []}]
        # Another tenant's network has the same addresses.
        self.subnets = [
            {'id': 'subnet-0', 'network_id': 'net-0', 'cidr': CIDR,
             'ip_version': 4, 'gateway_ip': GATEWAY, 'tags': ['pool-x']},
            {'id': 'subnet-1', 'network_id': 'net-1', 'cidr': CIDR,
             'ip_version': 4, 'gateway_ip': GATEWAY, 'tags': []}]
        self.ports = []

    @staticmethod
    def _match(items, filters):
        def matches(item):
            for name, value in filters.items():
                if name == 'tags':
                    if not set(value) <= set(item['tags']):
                        return False
                elif item.get(name) != value:
                    return False
            return True
        return [i for i in items if matches(i)]

    def list_subnetpools(self, **filters):
        return {'subnetpools': self._match(self.subnetpools, filters)}

    def create_subnetpool(self, body):
        pool = dict(body['subnetpool'], id=uuidutils.generate_uuid(),
                    created_at='2026-12-24T19:42:5%d' % len(self.subnetpools),
                    tags=[])
        self.subnetpools.append(pool)
        return {'subnetpool': pool}

    def list_subnets(self, **filters):
        return {'subnets': self._match(self.subnets, filters)}

    def list_networks(self, **filters):
        return {'networks': self._match(self.networks, filters)}

    def list_ports(self, **filters):
        return {'ports': []}

    def create_port(self, body):
        port = dict(body['port'], id='port-1', tags=[])
        self.ports.append(port)
        return {'port': port}

    def add_tag(self, resource, resource_id, tag):
        for item in getattr(self, resource):
            if item['id'] == resource_id and tag not in item['tags']:
                item['tags'].append(tag)


class TestDuplicateSubnetpools(base.TestKuryrBase):
    def setUp(self):
        super(TestDuplicateSubnetpools, self).setUp()
        self.neutron = FakeNeutron()
        p = mock.patch.object(controllers.app, 'neutron', self.neutron)
        p.start()
        self.addCleanup(p.stop)
        for name in ('tag', 'tag_ext'):
            p = mock.patch.object(controllers.app, name, True, create=True)
            p.start()
            self.addCleanup(p.stop)

    def _post(self, path, body):
        response = self.app.post(path, content_type='application/json',
                                 data=jsonutils.dumps(body))
        self.assertEqual(200, response.status_code, response.data)
        return jsonutils.loads(response.data)

    def _request_pool(self):
        return self._post('/IpamDriver.RequestPool', {
            'AddressSpace': 'global_scope', 'Pool': CIDR, 'SubPool': '',
            'Options': {'neutron.subnet.uuid': 'subnet-1'},
            'V6': False})['PoolID']

    def _create_network(self):
        self._post('/NetworkDriver.CreateNetwork', {
            'NetworkID': lib_utils.get_hash(),
            'IPv4Data': [{'AddressSpace': 'foo', 'Pool': CIDR,
                          'Gateway': GATEWAY + '/24'}],
            'IPv6Data': [],
            'Options': {'com.docker.network.generic': {
                'neutron.net.uuid': 'net-1',
                'neutron.subnet.uuid': 'subnet-1'}}})

    def _start_container(self, pool_id):
        self._post('/IpamDriver.RequestAddress', {
            'PoolID': pool_id, 'Address': '192.168.240.9', 'Options': {
                'com.docker.network.endpoint.macaddress':
                    'fa:16:3e:00:00:01'}})
        return self.neutron.ports[-1]['network_id']

    def _two_hosts_at_once(self):
        """Both look before either has created."""
        one = self._request_pool()
        with mock.patch.object(
                self.neutron, 'list_subnetpools',
                return_value={'subnetpools': []}):
            two = self._request_pool()
        return one, two

    def test_both_hosts_create_their_network_and_start_containers(self):
        one, two = self._two_hosts_at_once()
        self.assertNotEqual(one, two)

        self._create_network()
        self._create_network()

        # docker asks for addresses with the pool ID it was given.
        self.assertEqual('net-1', self._start_container(one))
        self.assertEqual('net-1', self._start_container(two))

    def test_a_third_host_uses_the_oldest_of_them(self):
        one, _ = self._two_hosts_at_once()
        self.neutron.subnetpools.reverse()

        self.assertEqual(one, self._request_pool())
        self._create_network()

        self.assertEqual(2, len(self.neutron.subnetpools))
        self.assertEqual('net-1', self._start_container(one))

    def test_the_subnet_of_another_tenant_is_left_alone(self):
        self._two_hosts_at_once()

        self._create_network()

        self.assertEqual(['pool-x'], self.neutron.subnets[0]['tags'])

    def test_pools_that_name_no_subnet_stay_ambiguous(self):
        # Without the subnet's tag they may be anybody's.
        self._two_hosts_at_once()

        response = self.app.post(
            '/IpamDriver.RequestPool', content_type='application/json',
            data=jsonutils.dumps({
                'AddressSpace': 'global_scope', 'Pool': CIDR, 'SubPool': '',
                'Options': {}, 'V6': False}))

        self.assertEqual(500, response.status_code)
