"""Tests for STEP 7 Classic .AWL / .STL source parser and used-address scanner."""

from step7_mcp.awl_analyzer import build_used_address_inventory, parse_awl_source
from step7_mcp.models import SymbolEntry

SAMPLE_AWL = """
ORGANIZATION_BLOCK OB 1
TITLE = Main Program Sweep (Cycle)
VERSION : 0.1
VAR_TEMP
  OB1_EV_CLASS : BYTE ;
  OB1_SCAN_1 : BYTE ;
END_VAR
BEGIN
NETWORK
TITLE = Call Motor & Tank Logic
      CALL FC 1
      CALL FB 10 , DB 10
       START := I 0.0
       STOP  := I 0.1
       RUN   := Q 4.0
END_ORGANIZATION_BLOCK

FUNCTION FC 1 : VOID
TITLE = Conveyor Control
AUTHOR : S7USER
FAMILY : CONV
VERSION : 1.0
BEGIN
NETWORK
TITLE = Interlock and Run
      // Comment mentioning I 99.7 and Q 88.0 should be ignored!
      A     I 0.0
      AN    I 0.1
      A     DB20.DBX 0.0
      L     S5T#5S
      SD    T 1
      A     T 1
      =     M 10.0
      =     Q 4.0
      L     PIW 256
      T     DB20.DBW 2
      L     MW 20
      T     PQW 272
END_FUNCTION

DATA_BLOCK DB 10
TITLE = Instance DB for FB 10
VERSION : 0.1
  FB 10
BEGIN
   RUN := FALSE;
END_DATA_BLOCK

DATA_BLOCK DB 20
TITLE = Shared Process Data
VERSION : 0.1
  STRUCT
   AUTO_ENABLE : BOOL := FALSE; // Auto mode enable bit
   PRESSURE_RAW : INT := 0; // Raw analog input value
  END_STRUCT ;
BEGIN
   AUTO_ENABLE := FALSE;
   PRESSURE_RAW := 0;
END_DATA_BLOCK
"""


def test_parse_multiple_awl_blocks():
    blocks = parse_awl_source(SAMPLE_AWL)
    assert len(blocks) == 4
    by_id = {b.raw_identifier: b for b in blocks}

    ob1 = by_id["OB 1"]
    assert ob1.block_type == "OB"
    assert ob1.network_count == 1
    assert "FC 1" in ob1.called_blocks
    assert "FB 10 (DB 10)" in ob1.called_blocks
    assert "I 0.0" in ob1.used_addresses
    assert "Q 4.0" in ob1.used_addresses

    fc1 = by_id["FC 1"]
    assert fc1.author == "S7USER"
    assert fc1.family == "CONV"
    assert "I 0.0" in fc1.used_addresses
    assert "I 0.1" in fc1.used_addresses
    assert "Q 4.0" in fc1.used_addresses
    assert "M 10.0" in fc1.used_addresses
    assert "MW 20" in fc1.used_addresses
    assert "PIW 256" in fc1.used_addresses
    assert "PQW 272" in fc1.used_addresses
    assert "T 1" in fc1.used_addresses
    assert "DB20.DBX 0.0" in fc1.used_addresses
    assert "DB20.DBW 2" in fc1.used_addresses
    # Comment addresses must NOT be picked up!
    assert "I 99.7" not in fc1.used_addresses
    assert "Q 88.0" not in fc1.used_addresses

    db10 = by_id["DB 10"]
    assert db10.is_instance_db is True
    assert db10.instance_of == "FB 10"

    db20 = by_id["DB 20"]
    assert db20.is_instance_db is False
    assert len(db20.db_fields) == 2
    assert db20.db_fields[0].name == "AUTO_ENABLE"
    assert db20.db_fields[1].data_type == "INT"


def test_used_address_inventory_and_filter():
    blocks = parse_awl_source(SAMPLE_AWL)
    existing = [SymbolEntry(symbol="I_ESTOP", address="I 0.0", data_type="BOOL", comment="Emergency Stop")]

    io_inv = build_used_address_inventory(blocks, existing_symbols=existing, areas={"I", "Q", "PIW", "PQW"})
    addrs = {item.address: item for item in io_inv}
    assert set(addrs.keys()) == {"I 0.0", "I 0.1", "Q 4.0", "PIW 256", "PQW 272"}
    assert addrs["I 0.0"].current_symbol == "I_ESTOP"
    assert addrs["I 0.1"].current_symbol == ""
    assert "OB 1" in addrs["I 0.0"].used_in_blocks
    assert "FC 1" in addrs["I 0.0"].used_in_blocks
